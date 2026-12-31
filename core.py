"""公共基础设施：日志、CDP 连接、场景切换、进程看护。

各功能模块只依赖这里，不互相依赖，便于单独阅读和调试。
"""

from __future__ import annotations

import gc
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path

try:
    import resource
except ImportError:          # Windows 兜底（本项目主要运行 macOS/Linux）
    resource = None

from playwright.sync_api import sync_playwright

CDP_URL = "http://127.0.0.1:9222"
# 连接 CDP 的超时：默认 180s 太长，浏览器半死时会把「启动」拖成几分钟毫无反应；
# 20s 内连不上就当作失败，连续失败后由 connect_with_retry 杀掉 Chrome 重开
CDP_TIMEOUT_MS = int(os.environ.get("GAME_BOT_CDP_TIMEOUT_MS", "20000"))
DEBUG_PORT = 9222
PAGE_KEYWORD = "xjskp"
GAME_URL = "https://www.wanyiwan.top/game/xjskp"
# 花园管家控制台：Chrome 重启后原标签页会丢失，连上浏览器后要显式补开。
# 统一用 localhost（与桌面启动脚本一致）；127.0.0.1 视为同一站点，避免开成两个标签页
CONSOLE_PORT = int(os.environ.get("GK_PORT", "8642"))
CONSOLE_URL = f"http://localhost:{CONSOLE_PORT}"
# Chrome 136+ 不再允许默认配置目录开启调试端口，必须用独立配置目录；
# 这里沿用已经登录过游戏的目录，可用 GAME_BOT_PROFILE 覆盖
PROFILE_DIR = Path(os.environ.get(
    "GAME_BOT_PROFILE", Path(__file__).resolve().parent / ".chrome-profile"))
LOG_DIR = Path(__file__).resolve().parent / "logs"
# 超过这么久没有完成一轮（被请求挂死/系统休眠卡住），主动退出交给 run.sh 重启
STALL_LIMIT = float(os.environ.get("GAME_BOT_STALL_SEC", 900))

STOP = False                  # 收到停止信号后置 True，各模块循环都会检查
PROGRESS = [time.time()]      # 最近一次完成一轮的时间，供看门线程判断是否卡死
RQST_FAILS = 0                # 连续「请求发出但没有回包」的次数
RQST_RESTART = 4              # 连续无回包达到该次数：直接重启 Chrome 自愈
RQST_FAIL_TTL = 300.0         # 超过这么久没有新的无回包，旧计数作废（避免陈旧计数误判）
_last_fail_at = [0.0]         # 最近一次「无回包」的时间
_last_launch = [0.0]          # 上次尝试拉起 Chrome 的时间（节流）
_last_enter_tap = [0.0]       # 上次点「开始游戏」的时间（全局节流，避免重复压入主场景）
# 服务端拒绝（5000 / 操作未生效 / 任务列表失败）在短时间密集出现 = 已被限流或风控，
# 继续重试只会不断刷新「数据异常」锁定时间，必须立即停机。
DENY_TIMES: list[float] = []
DENY_WINDOW = 60.0
DENY_LIMIT = 12
_ban_cache = {"at": 0.0, "text": ""}
# 风控锁号：置真后进程收尾要关闭浏览器。锁号期间残留页面会自己重试登录/请求，
# 把服务端「请于 xx 后重试」的时间越刷越长。
RISK_LOCKED = False

# ---- 健康监控 / 僵死检测 ----
STALL_WARN = float(os.environ.get("GAME_BOT_STALL_WARN_SEC", 300))       # 主循环无推进告警
MODULE_WARN = float(os.environ.get("GAME_BOT_MODULE_WARN_SEC", 180))     # 单模块执行超时告警
# 8GB 机器实测（135 次采样）：Chrome 常驻 2.4~2.8GB，中位 2523MB、P90 2921MB、最高 3635MB，
# 这个区间系统内存仍有 ~50% 富余、pageout 基本不动，属于正常水位；
# 真正开始吃紧是 3.2GB 以上（swap 接近 3GB 上限、开始频繁换页），
# 所以告警线定在 3000MB（与重启线对齐），不再对 2.4~2.8GB 的常态占用误报。
MEM_ALERT_MB = float(os.environ.get("GAME_BOT_MEM_ALERT_MB", 3000))      # 合计内存告警阈值
MEM_RESTART_MB = float(os.environ.get("GAME_BOT_MEM_RESTART_MB", 3000))  # 内存硬阈值：重启浏览器
MEM_RESTART_HARD_MB = float(os.environ.get("GAME_BOT_MEM_RESTART_HARD_MB", 3600))  # 绝对上限
# 只看 RSS 会在系统内存有富余时误重启；要求系统确实在换页（swap 已用超过该值）
SWAP_RESTART_MB = float(os.environ.get("GAME_BOT_SWAP_RESTART_MB", 1500))
# 只有程序自身 RSS 上涨才值得 GC（gc.collect 管不到 Chrome 的内存）
PROC_GC_MB = float(os.environ.get("GAME_BOT_PROC_GC_MB", 300))
CPU_ALERT = float(os.environ.get("GAME_BOT_CPU_ALERT", 90))              # CPU 告警阈值（按核归一）
HEALTH_FILE = LOG_DIR / "health_state.json"
MEM_HISTORY = LOG_DIR / "mem_history.jsonl"     # 分钟级内存轨迹，供阈值调参
_MEM_HIST = {"minute": "", "count": 0}

_HEALTH = {
    "module": "",              # 当前正在执行的模块
    "module_since": 0.0,       # 当前模块开始时间
    "module_last": {},         # 最近一次各模块耗时
}
_HEALTH_LOCK = threading.Lock()
_RESTART_REQ = [0.0, ""]       # 健康监控请求主循环重启浏览器：[时间, 原因]



class NetworkDown(RuntimeError):
    """检测到游戏里的断线提示（网络已断开连接！），上层应立即重连"""


UNLOCK_JS = """
() => {
  const cc = document.getElementById('game-iframe').contentWindow.cc;
  const n = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell/PHomeScene');
  if (n) return { ok: false, reason: 'not-locked' };
  const layer = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell/PSavePowerScene/tray_display/module_SavePowerLayer');
  if (!layer) return { ok: false, reason: '没有省电锁屏，可能是其他场景' };
  const c = (layer._components || []).find(x => x._proxy);
  const px = c && c._proxy;
  if (!px || !px._slider) return { ok: false, reason: '滑动条未就绪' };
  px._slider.progress = 1;
  px._checkSlider();
  return { ok: true };
}
"""

RETURN_HOME_JS = """
() => {
  const cc = document.getElementById('game-iframe').contentWindow.cc;
  const G = document.getElementById('game-iframe').contentWindow.G;
  const shell = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell');
  if (!shell) return { ok: false, reason: '场景根不存在' };
  const names = shell.children.map(n => n.name);
  if (names.includes('PHomeScene')) return { ok: false, reason: 'already-home' };
  // 还停在进入界面/加载中时不要 pop：会把游戏自己的场景栈搞乱（重复的 PHomeScene 就是这么来的）
  const disp = 'Canvas/root/safeRoot/uiStage/contentSceneShell/contentScene/tray_display/';
  if (cc.find(disp + 'module_IndexEnter') || cc.find(disp + 'module_IndexLoading')) {
    return { ok: false, reason: 'at-enter' };
  }
  try {
    G.uiMgr.pop();
  } catch (e) {
    return { ok: false, reason: '返回主场景失败: ' + e.message };
  }
  return { ok: true, scene: names.join(',') };
}
"""

DEDUPE_HOME_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const cc = W.cc, G = W.G;
  const shell = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell');
  if (!shell || !G || !G.uiMgr) return { renamed: [], total: 0 };
  const homes = shell.children.filter(n => n.name === 'PHomeScene');
  if (homes.length <= 1) return { renamed: [], total: homes.length };
  // 只有当前 UI 场景就是 PHomeScene 时才能确定哪份是真的，否则不动
  const sc = G.uiMgr.curScene;
  if (!sc || String(sc.name || '').indexOf('PHomeScene') !== 0 || !sc.node) {
    return { renamed, total: homes.length };
  }
  const keep = homes.indexOf(sc.node) >= 0 ? sc.node : homes[homes.length - 1];
  const renamed = [];
  for (const n of homes) {
    if (n === keep) continue;
    n.name = 'PHomeScene_stale';
    renamed.push(n.name);
  }
  return { renamed, total: homes.length };
}
"""

PLAY_STATE_JS = """
() => {
  // 不同系统/浏览器版本下小程序的 iframe id 与引擎挂载点可能不同：
  // 先按 id 找，找不到再从所有 iframe 里挑一个能读到 cc/G 的；
  // 任何一步失败都把原因写进 err，避免外层只能看到「未进主界面」这种笼统结论。
  let f = null;
  const frames = [];
  try {
    const list = Array.from(document.querySelectorAll('iframe'));
    for (const x of list) frames.push({ id: x.id || '', src: String(x.src || '').slice(0, 120) });
    f = document.getElementById('game-iframe') || null;
    if (!f) {
      f = list.find(x => {
        try { const w = x.contentWindow; return !!(w && (w.cc || w.G)); } catch (e) { return false; }
      }) || null;
    }
  } catch (e) { return { iframe: false, cc: false, g: false, err: 'scan:' + e.message, frames: frames }; }
  if (!f) return { iframe: false, cc: false, g: false, err: 'no-iframe', frames: frames };

  let cw = null;
  try { cw = f.contentWindow; } catch (e) { return { iframe: true, cc: false, g: false, err: 'window:' + e.message, frames: frames }; }
  if (!cw) return { iframe: true, cc: false, g: false, err: 'no-window', frames: frames };
  if (!cw.cc) return { iframe: true, cc: false, g: false, err: 'no-cc', frames: frames };

  try {
    const cc = cw.cc;
    const shell = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell');
    const home = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell/PHomeScene');
    const disp = 'Canvas/root/safeRoot/uiStage/contentSceneShell/contentScene/tray_display/';
    const enter = cc.find(disp + 'module_IndexEnter');
    const loading = cc.find(disp + 'module_IndexLoading');
    // shell=false 表示还停在预加载画面（游戏场景根都没建出来），用于判定加载卡死
    // g=false 表示引擎已加载但游戏主逻辑没初始化（冷启动常见），只能重载页面才能救
    return { iframe: true, cc: true, g: !!cw.G, shell: !!shell, home: !!home,
             enter: !!enter, loading: !!loading, frames: frames };
  } catch (e) {
    return { iframe: true, cc: true, g: !!cw.G, err: 'find:' + e.message, frames: frames };
  }
}
"""

# 平台有两种页面结构：
#   1) 常规版：游戏挂在 <iframe id="game-iframe" src=".../gameIframe">，window.cc 直接可读；
#   2) /web/ 版（支付宝 PC 游戏渲染器）：外层 iframe 没有 id，游戏引擎嵌在 /web/ 包装页
#      下面更深的 render 子帧里，只能从顶层页面逐层 contentWindow 摸下去。
# 这里统一做一层「取游戏窗口」的桥：页面内先按 id 找，找不到就递归遍历所有 window，
# 挑第一个能读到 cc 的，返回一个带 contentWindow / getBoundingClientRect 的句柄，
# 让所有模块里写死的 document.getElementById('game-iframe').contentWindow 都不必改。
GAME_FRAME_JS = """
(() => {
  if (window.__gkIframe) return;
  const MAXD = 6;
  const native = () => document.getElementById('game-iframe');

  const findWin = (w, d) => {
    if (!w || d > MAXD) return null;
    try { if (w.cc) return w; } catch (e) {}
    let n = 0;
    try { n = w.frames.length; } catch (e) { return null; }
    for (let i = 0; i < n; i++) {
      let cw = null;
      try { cw = w.frames[i]; } catch (e) { continue; }
      const hit = findWin(cw, d + 1);
      if (hit) return hit;
    }
    return null;
  };

  let host = null, win = null, scanned = 0;

  const resolve = () => {
    const el = native();
    if (el) {
      let w = null;
      try { w = el.contentWindow; } catch (e) {}
      try { if (w && w.cc) { host = el; win = w; window.__gkHost = null; return true; } } catch (e) {}
    }
    try { if (win && win.cc) return true; } catch (e) { win = null; }
    const now = Date.now();
    // 游戏包还在下载时扫不到，节流避免每次取窗口都全量遍历
    if (now - scanned < 4000) return false;
    scanned = now;
    for (const el2 of Array.from(document.querySelectorAll('iframe'))) {
      let w = null;
      try { w = el2.contentWindow; } catch (e) { continue; }
      const hit = findWin(w, 0);
      if (hit) { host = el2; win = hit; window.__gkHost = el2; return true; }
    }
    host = null; win = null; window.__gkHost = null;
    return false;
  };

  window.__gkIframe = () => {
    if (!resolve()) return null;
    if (host === native()) return null;   // 原生可用时交回原生元素，保持原有行为
    const h = host, w = win;
    return {
      id: 'game-iframe',
      contentWindow: w,
      getBoundingClientRect: () => h.getBoundingClientRect(),
      get clientWidth() { return h.clientWidth; },
      get clientHeight() { return h.clientHeight; },
      get offsetWidth() { return h.offsetWidth; },
      get offsetHeight() { return h.offsetHeight; },
      get src() { return h.src; },
      style: h.style
    };
  };
})();
"""

_FRAME_REF = "document.getElementById('game-iframe')"
_FRAME_REF_SAFE = ("((window.__gkIframe && window.__gkIframe()) || "
                   "document.getElementById('game-iframe'))")


def _rewrite_js(expr):
    """把注入脚本里的 iframe 取法改成「先问桥、再退回原生 id」"""
    if isinstance(expr, str) and _FRAME_REF in expr:
        return expr.replace(_FRAME_REF, _FRAME_REF_SAFE)
    return expr


def attach(page):
    """给游戏页挂上取窗口的桥（页面重载后由 init script 自动续上）"""
    if getattr(page, "_gkAttached", False):
        return page
    try:
        page.add_init_script(GAME_FRAME_JS)
    except Exception:
        pass
    try:
        page.evaluate(GAME_FRAME_JS)
    except Exception:
        pass
    for name in ("evaluate", "evaluate_handle"):
        orig = getattr(page, name, None)
        if orig is None:
            continue

        def wrapper(expression, *a, __orig=orig, **kw):
            return __orig(_rewrite_js(expression), *a, **kw)

        try:
            setattr(page, name, wrapper)
        except Exception:
            # 打不了补丁就只保留 init script：行为回到旧版，不影响其它逻辑
            return page
    try:
        page._gkAttached = True
    except Exception:
        pass
    return page


NET_DOWN_JS = """
() => {
  const hit = (t) => typeof t === 'string'
    && (t.indexOf('网络已断开') >= 0 || t.indexOf('网络断开') >= 0 || t.indexOf('断开连接') >= 0);
  const f = document.getElementById('game-iframe');
  const W = f && f.contentWindow;
  if (!W) return { down: false };
  // 1) DOM 文案：有的平台把断线提示做成 DOM 层
  try { if (hit(W.document.body && W.document.body.innerText)) return { down: true, src: 'iframe-dom' }; } catch (e) {}
  try { if (hit(document.body && document.body.innerText)) return { down: true, src: 'page-dom' }; } catch (e) {}
  // 2) 游戏内激活节点上的文字：断线 toast 是临时创建的弹窗，出现时才扫得到
  const cc = W.cc;
  const scene = cc && cc.director && cc.director.getScene();
  if (!scene) return { down: false };
  let found = null;
  const walk = (n) => {
    if (found) return;
    if (!n.activeInHierarchy) return;
    for (const c of (n._components || [])) {
      const s = (c && (c.string || c._string || c._text)) || '';
      if (hit(s)) { found = s; return; }
    }
    for (const ch of n.children) { walk(ch); if (found) return; }
  };
  walk(scene);
  return found ? { down: true, src: 'label', text: found } : { down: false };
}
"""

TAP_ENTER_JS = """
() => {
  const cc = document.getElementById('game-iframe').contentWindow.cc;
  const n = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell/contentScene/tray_display/module_IndexEnter');
  if (!n) return { ok: false };
  const c = (n._components || []).find(x => x._proxy);
  if (!c || typeof c._proxy._tap_btn_enter !== 'function') return { ok: false };
  c._proxy._tap_btn_enter();
  return { ok: true };
}
"""

FULLSCREEN_DOM_JS = """
() => {
  const ok = (el) => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0;
  };
  // 优先按按钮 class（如 fullScreenBtn-xxx）找，再退回按文案找
  const btn = document.querySelector('[class*="fullScreenBtn" i]');
  if (ok(btn) && (btn.textContent || '').includes('全屏')) return btn;
  for (const el of document.querySelectorAll('body *')) {
    if (!ok(el)) continue;
    const txt = (el.textContent || '').trim();
    const tip = ((el.getAttribute('aria-label') || '') + ' ' + (el.getAttribute('title') || '')).trim();
    if (txt === '全屏' || tip.includes('全屏')) return el;
  }
  return null;
}
"""

FULLSCREEN_STATE_JS = "() => /退出全屏/.test(document.body.innerText || '')"

FULLSCREEN_NODE_JS = """
() => {
  const f = document.getElementById('game-iframe');
  const win = f && f.contentWindow;
  const cc = win && win.cc;
  if (!cc) return { ok: false, reason: 'cc 未就绪' };
  const scene = cc.director.getScene();
  if (!scene) return { ok: false, reason: '场景未就绪' };
  const hits = [];
  const walk = (n) => {
    if (!n.activeInHierarchy) return;
    let label = '';
    for (const c of (n._components || [])) {
      if (c && typeof c.string === 'string' && c.string.trim()) label = c.string.trim();
    }
    if (label === '全屏' || /full[\\s_-]?screen/i.test(n.name)) hits.push({ n, label });
    for (const ch of n.children) walk(ch);
  };
  walk(scene);
  if (!hits.length) return { ok: false, reason: '未找到全屏按钮' };
  const hit = hits[0];
  // 用 UI 世界坐标换算成 iframe 内 CSS 像素，交给真实鼠标点击（全屏需要用户手势）
  // cc.game.canvas 在某些环境不是 DOM 元素（没有 getBoundingClientRect），逐个兜底
  const rectOf = (el) => (el && typeof el.getBoundingClientRect === 'function') ? el.getBoundingClientRect() : null;
  const ifr = rectOf(f) || { left: 0, top: 0, width: 0, height: 0 };
  let rect = rectOf(cc.game && cc.game.canvas)
          || rectOf(win.document && win.document.querySelector && win.document.querySelector('canvas'));
  if (!rect || !rect.width || !rect.height) rect = ifr;
  const vs = cc.view.getVisibleSize();
  return {
    ok: true,
    name: hit.n.name,
    label: hit.label,
    x: rect.left + rect.width / 2 + hit.n.worldPosition.x * (rect.width / vs.width),
    y: rect.top + rect.height / 2 - hit.n.worldPosition.y * (rect.height / vs.height),
  };
}
"""


def note_rqst(ok: bool) -> None:
    """记录一次请求是否收到回包；连续无回包累计到 RQST_RESTART 次由主循环重启浏览器"""
    global RQST_FAILS
    if ok:
        RQST_FAILS = 0
        DENY_TIMES.clear()      # 有成功写请求说明账号仍正常，清空拒绝计数
    else:
        RQST_FAILS += 1
        _last_fail_at[0] = time.time()


def rqst_fails() -> int:
    """当前有效的「连续无回包」次数：长时间没有新的失败就作废旧计数

    避免某次偶然的超时留下陈旧计数，让每一轮都被误判成「请求层挂死」。
    """
    global RQST_FAILS
    if RQST_FAILS and time.time() - _last_fail_at[0] > RQST_FAIL_TTL:
        RQST_FAILS = 0
    return RQST_FAILS


def network_down(page) -> str | None:
    """检查游戏是否弹出断线提示（网络已断开连接！）。命中返回提示来源，否则 None"""
    try:
        res = page.evaluate(NET_DOWN_JS) or {}
    except Exception:
        return None
    if not res.get("down"):
        return None
    return res.get("text") or res.get("src") or "网络已断开连接"


def touch_tap(page, x: float, y: float) -> None:
    """用 CDP 派发一次触摸点击：游戏里的按钮只认 touch，鼠标事件不响应"""
    cdp = page.context.new_cdp_session(page)
    try:
        cdp.send("Input.dispatchTouchEvent", {
            "type": "touchStart",
            "touchPoints": [{"x": x, "y": y, "radiusX": 2, "radiusY": 2, "force": 1}],
        })
        time.sleep(0.12)
        cdp.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    finally:
        try:
            cdp.detach()
        except Exception:
            pass


# --------------------------------------------------------------------------
# 日志模块归属
# --------------------------------------------------------------------------
# 日志按「产生它的源文件」强制归属到对应业务模块，不再依赖关键词猜测：
#   * 每个业务文件只输出本模块日志，模块名取自下表；
#   * 同一文件里替别的业务输出的日志（如 garden.py 里的竞赛排产），
#     调用 core.log(..., mod="公会竞赛") 显式覆盖；
#   * 未登记的文件只会落到「未分类」，不会被模糊塞进「系统」。
# 模块名必须与 modules.LOG_MODULES 一致，规则文档见 docs/开发说明书.md「日志分类规则」。
_MODULE_BY_FILE = {
    "garden.py": "鲜花种植",
    "flower_stats.py": "我的鲜花",
    "water_drops.py": "我的水滴",
    "customer_orders.py": "顾客订单",
    "resident_orders.py": "居民订单",
    "team_orders.py": "居民订单",
    "flower_shop.py": "花艺售卖",
    "pearl.py": "采集珍珠",
    "guild.py": "公会种植",
    "fml_race.py": "公会竞赛",
    "welfare.py": "福利宝箱",
    "shop.py": "我的商城",
    "feast.py": "巧手烹糕",
    "share_rewards.py": "分享奖励",
    "ad_close.py": "弹窗清理",
    "meow_shop.py": "喵铺消消",
    "spool_auto.py": "梳丝引线",
    "game_auto.py": "系统",
    "core.py": "系统",
}


def module_for_file(path: str) -> str:
    """源文件 → 日志模块名；未登记的文件返回「未分类」"""
    return _MODULE_BY_FILE.get(os.path.basename(path or ""), "未分类")


def _caller_module() -> str:
    """向上找到第一个不在 core.py 里的调用帧，按它的源文件确定模块"""
    frame = sys._getframe(1)
    while frame is not None:
        name = os.path.basename(frame.f_code.co_filename)
        if name != "core.py":
            return module_for_file(name)
        frame = frame.f_back
    return "系统"


LOG_RETENTION_DAYS = 7
_LOG_TIME_RE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]")
_LEGACY_TIME_RE = re.compile(r"^\[\d{2}:\d{2}:\d{2}\]")
_last_log_clean_day = [None]   # 上次清理日志的日期：每天 12:00 之后只清理一次


def _trim_log_file(path: Path, cutoff: datetime) -> None:
    """把单个日志文件中早于 cutoff 的行删掉（原地覆盖，兼容已打开的追加句柄）"""
    if not path.exists():
        return
    tmp = path.with_name(path.name + ".trim")
    current = None          # 多行日志（如 traceback）继承上一条带日期的日志时间
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as src, \
                open(tmp, "w", encoding="utf-8") as dst:
            for line in src:
                m = _LOG_TIME_RE.match(line)
                if m:
                    try:
                        current = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S")
                    except ValueError:
                        current = None
                elif _LEGACY_TIME_RE.match(line):
                    current = None      # 旧格式没有日期，视为过期历史
                if current is None or current < cutoff:
                    continue
                dst.write(line)
        # 原地写回：stdout.log 被 run.sh 以追加方式打开，替换 inode 会导致后续输出丢失
        with open(tmp, "r", encoding="utf-8") as src, \
                open(path, "w", encoding="utf-8") as dst:
            shutil.copyfileobj(src, dst)
    except OSError:
        return
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def cleanup_old_logs(force: bool = False) -> None:
    """运行日志只保留最近 7 天；每天 12:00 之后清理一次（force=True 立即执行）"""
    now = datetime.now()
    if not force:
        # 12:00 之前不清理；当天已经清过就不再重复（进程重启后最多再补一次）
        if now.hour < 12 or _last_log_clean_day[0] == now.date():
            return
        _last_log_clean_day[0] = now.date()
    cutoff = now - timedelta(days=LOG_RETENTION_DAYS)
    ts = time.time()
    for name in ("game_auto.log", "stdout.log"):
        _trim_log_file(LOG_DIR / name, cutoff)
    # 清理轮转/归档文件
    for p in LOG_DIR.glob("*.log.*"):
        try:
            if p.stat().st_mtime < ts - LOG_RETENTION_DAYS * 86400:
                p.unlink()
        except OSError:
            pass


def log(msg: str, mod: str | None = None) -> None:
    """写一条运行日志。

    格式：[YYYY-MM-DD HH:MM:SS] [模块名] 正文
    mod 为空时按调用方源文件自动归属；跨模块业务日志传 mod 显式指定。
    """
    cleanup_old_logs()
    module = mod or _caller_module()
    line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] [{module}] {msg}"
    try:
        print(line, flush=True)
    except BrokenPipeError:  # 管道被 head 之类提前关闭
        pass
    LOG_DIR.mkdir(exist_ok=True)
    with open(LOG_DIR / "game_auto.log", "a", encoding="utf-8") as f:
        f.write(line + "\n")


def fmt_secs(s: int) -> str:
    s = max(0, int(s))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def cdp_ready(timeout: float = 1.0) -> bool:
    """调试端口是否已就绪"""
    try:
        with urllib.request.urlopen(f"{CDP_URL}/json/version", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def console_ready(timeout: float = 1.5) -> bool:
    """控制台服务（默认 127.0.0.1:8642）是否已在运行（探测用 IP，避免 localhost 解析到 ::1）"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{CONSOLE_PORT}/", timeout=timeout) as r:
            return r.status == 200
    except Exception:
        return False


def is_console_page(url: str) -> bool:
    """控制台标签页判断：localhost / 127.0.0.1 是同一个站点，任一存在就不再重复开"""
    url = url or ""
    return any(url.startswith(f"http://{host}:{CONSOLE_PORT}")
               for host in ("localhost", "127.0.0.1"))


def is_blank_page(url: str) -> bool:
    """Chrome 启动自带的空白页/新标签页：白占一个渲染进程"""
    url = url or ""
    return not url or url == "about:blank" or url.startswith("chrome://newtab")


def prune_pages(ctx, keep=None) -> int:
    """串行化：同一时刻只保留 1 个游戏页 + 1 个控制台页，多余的关掉。

    重复页面的来源：Chrome 崩溃/重启后旧页残留、connect() 在游戏页还没跳转完时又开了一个、
    WebUI 并发动作各开一个。每个残留页都是独立渲染进程（几百 MB），8G 内存的机器必须回收。
    """
    try:
        pages = list(ctx.pages)
    except Exception:
        return 0
    if keep is None:
        keep = next((p for p in pages if PAGE_KEYWORD in (p.url or "")), None)
    closed = 0
    console_kept = False
    for p in pages:
        if p is keep:
            continue
        try:
            url = p.url or ""
        except Exception:
            continue
        if is_console_page(url):
            if not console_kept:
                console_kept = True
                continue
        elif PAGE_KEYWORD not in url and not is_blank_page(url):
            # 既不是游戏页/控制台页，也不是空白页：可能是手动开的调试页，不动
            continue
        try:
            p.close()
            closed += 1
        except Exception:
            pass
    if closed:
        log(f"回收多余标签页 {closed} 个（只留 1 个游戏页 + 1 个控制台页）", mod="回收")
    return closed


# ===== 风控信号检测：游戏内出现「数据异常 / 第三方工具」类提示时立即停机 =====
# 服端提示实测为「温馨提示 + RichText」，文本会拆成多段 Label/RichText 的 _string，
# 旧实现只取 cc.Label 的 string、且只扫 8 层，容易漏；这里遍历全部组件与更深层级。
BAN_CHECK_JS = """
() => {
  const f = document.getElementById('game-iframe');
  const W = f && f.contentWindow;
  const cc = W && W.cc;
  if (!cc || !cc.director) return '';
  const scene = cc.director.getScene();
  if (!scene) return '';
  const hits = [];
  const bad = (s) => s && (s.indexOf('数据异常') >= 0 || s.indexOf('第三方') >= 0
                           || s.indexOf('加急修复') >= 0 || s.indexOf('非官方') >= 0
                           || s.indexOf('无法正常登录') >= 0);
  const walk = (n, d) => {
    if (!n || d > 24 || hits.length > 3) return;
    if (n.activeInHierarchy !== false) {
      for (const c of (n._components || [])) {
        let s = '';
        try { s = c && (c.string !== undefined ? c.string : c._string); } catch (e) {}
        if (typeof s === 'string' && bad(s)) {
          const t = s.replace(/<[^>]+>/g, '').trim().slice(0, 80);
          if (t && hits.indexOf(t) < 0) hits.push(t);
        }
      }
    }
    for (const ch of (n.children || [])) walk(ch, d + 1);
  };
  try { walk(scene, 0); } catch (e) { return ''; }
  return hits.join(' | ');
}
"""


def check_ban(page, force: bool = False) -> str:
    """命中风控提示时返回提示文本，否则返回空串（只读，无副作用；2 秒节流）"""
    now = time.time()
    if not force and now - _ban_cache["at"] < 2.0:
        return _ban_cache["text"]
    try:
        text = (page.evaluate(BAN_CHECK_JS) or "").strip()
    except Exception:
        return _ban_cache["text"] if _ban_cache["text"] else ""
    _ban_cache["at"] = now
    _ban_cache["text"] = text
    return text


def note_ban(text: str, kind: str = "") -> None:
    """命中游戏内「数据异常 / 第三方工具」提示：落盘 ban_state、立即停机并标记收尾关浏览器。

    只在第一次命中时写盘：重复命中不再刷新 ban_state 时间，避免把 watchdog 的
    冷却/人工确认标记一直往后推。
    """
    global STOP, RISK_LOCKED
    if RISK_LOCKED:
        STOP = True
        return
    RISK_LOCKED = True
    try:
        LOG_DIR.mkdir(exist_ok=True)
        with open(LOG_DIR / "ban_state.json", "w", encoding="utf-8") as f:
            json.dump({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "text": text}, f,
                      ensure_ascii=False)
    except OSError:
        pass
    log(f"[风控] 检测到异常提示：{text}" + (f"（{kind}）" if kind else "")
        + " —— 立即停止挂机并关闭浏览器，请人工确认账号状态", mod="风控")
    STOP = True


def note_denied(kind: str = "") -> bool:
    """记录一次「服务端拒绝」；60 秒内累计过密说明已被限流/风控，立即停机。

    典型拒绝：code=5000、任务列表读取失败、地块操作状态未变化。
    任何一次成功写请求都会通过 note_rqst(True) 清空计数，正常业务失败不会误判。
    """
    global STOP, RISK_LOCKED
    now = time.time()
    DENY_TIMES.append(now)
    while DENY_TIMES and now - DENY_TIMES[0] > DENY_WINDOW:
        DENY_TIMES.pop(0)
    if len(DENY_TIMES) < DENY_LIMIT or STOP:
        return False
    text = f"60 秒内服务端拒绝 {len(DENY_TIMES)} 次（最近：{kind or '未知'}）"
    RISK_LOCKED = True
    try:
        LOG_DIR.mkdir(exist_ok=True)
        with open(LOG_DIR / "ban_state.json", "w", encoding="utf-8") as f:
            json.dump({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "text": text},
                      f, ensure_ascii=False)
    except OSError:
        pass
    log(f"[风控] {text} —— 立即停止挂机并关闭浏览器，避免继续请求刷新账号限制时间", mod="风控")
    STOP = True
    return True


def risk_stop(kind: str = "") -> None:
    """写请求被服务端 code=5000 拒绝：立即停机。

    实战记录：2026-12-20 03:08 花架上架 5000 后 5 秒锁号；2026-12-20 16:26:50
    顾客单制作 5000 与锁号同一秒。写请求被拒后再发请求只会加重判定，
    所以这里不等累计次数，一次就停。
    """
    global STOP, RISK_LOCKED
    if STOP:
        return
    text = f"写请求被服务端拒绝（{kind or '未知'}，code=5000），立即停机避免锁号"
    RISK_LOCKED = True
    try:
        LOG_DIR.mkdir(exist_ok=True)
        with open(LOG_DIR / "ban_state.json", "w", encoding="utf-8") as f:
            json.dump({"at": time.strftime("%Y-%m-%d %H:%M:%S"), "text": text},
                      f, ensure_ascii=False)
    except OSError:
        pass
    log(f"[风控] {text} —— 立即停止挂机并关闭浏览器，请人工确认账号状态后再启动", mod="风控")
    STOP = True


# ===== 写请求取证：被服务端拒绝（5000）时留下请求参数与本地快照 =====
# 下次锁号可以直接区分「订单过期/已被替换」「花艺库存不符」「配方未解锁」等原因，
# 不用再靠日志猜。
DENIED_CALL_LOG = LOG_DIR / "order_calls.jsonl"


def log_denied_call(kind: str, payload: dict | None = None) -> None:
    """把一次被拒写请求的参数 + 本地快照追加到 logs/order_calls.jsonl（尽力而为）"""
    try:
        rec = {"at": time.strftime("%Y-%m-%d %H:%M:%S"), "kind": kind}
        rec.update(payload or {})
        DENIED_CALL_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(DENIED_CALL_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except (OSError, TypeError, ValueError) as e:
        log(f"[取证] 写入 {DENIED_CALL_LOG.name} 失败：{e!r}")



# ===== 广告领奖链路：建单 → 模拟观看 → 领取 =====
# 旧客户端：不用 UT.share：它内部有个「分享进行中」的闭包标记，一旦某次流程被中断
# （例如广告播放中途点了停止），标记永久为真，之后所有 UT.share 调用都会静默无操作、
# 连回调都不触发。直接走 shareMgr 的建单 + 领取协议可绕开这个卡死的标记。
# 新客户端（2026-12-15 热更后）：shareMgr 只剩 netShare/netAfterShare，
# createShareVideoOrder/getShareVideoOrderCipher 已移除，改走 UT.share：
# 调用方已注入的 SDK mock 让 loadVideo/playVideo 直接成功，游戏随后自己请求
# gs.usr.share 领取（ext 原样透传 id/opType）。
AD_SHARE_ORDER_JS = """
([shareId, opType, extra]) => new Promise((resolve) => {
  const W = document.getElementById('game-iframe').contentWindow, G = W.G;
  const sm = G && G.shareMgr;
  if (!sm) return resolve(JSON.stringify({ ok: false, reason: 'shareMgr 不可用' }));
  if (typeof sm.createShareVideoOrder !== 'function'
      || typeof sm.getShareVideoOrderCipher !== 'function') {
    return resolve(JSON.stringify({ ok: false, fallback: 'ut' }));
  }
  const em = (e) => {
    if (!e) return '未知错误';
    if (typeof e === 'string') return e;
    if (e.msg) return String(e.msg);
    if (e.message) return String(e.message);
    try { return Object.keys(e).map(k => k + '=' + String(e[k])).join(','); } catch (_) { return String(e); }
  };
  const ext = Object.assign({}, extra || {}, { shareId: shareId, opType: opType });
  W.__adShareExt = ext;
  let done = false;
  const finish = (v) => { if (!done) { done = true; resolve(JSON.stringify(v)); } };
  setTimeout(() => finish({ ok: false, reason: '建单超时' }), 12000);
  try {
    sm.createShareVideoOrder(ext, (r) => {
      try {
        ext.cipher = sm.getShareVideoOrderCipher(r) || '';
        finish({ ok: !!ext.cipher, cipherLen: ext.cipher.length });
      } catch (e) { finish({ ok: false, reason: String(e) }); }
    }, (e) => finish({ ok: false, reason: em(e) }));
  } catch (e) { finish({ ok: false, reason: String(e) }); }
})
"""

AD_SHARE_CLAIM_JS = """
([shareId, opType]) => new Promise((resolve) => {
  const W = document.getElementById('game-iframe').contentWindow, G = W.G;
  const sm = G && G.shareMgr;
  if (!sm) return resolve(JSON.stringify({ ok: false, reason: 'shareMgr 不可用' }));
  const em = (e) => {
    if (!e) return '未知错误';
    if (typeof e === 'string') return e;
    if (e.msg) return String(e.msg);
    if (e.message) return String(e.message);
    try { return Object.keys(e).map(k => k + '=' + String(e[k])).join(','); } catch (_) { return String(e); }
  };
  const ext = W.__adShareExt || { shareId: shareId, opType: opType };
  let done = false;
  const finish = (v) => { if (!done) { done = true; resolve(JSON.stringify(v)); } };
  setTimeout(() => finish({ ok: false, reason: '领取超时' }), 12000);
  try {
    sm.netShare(shareId, ext,
      (r) => finish({ ok: true, keys: Object.keys(r || {}) }),
      (e) => finish({ ok: false, reason: em(e) }));
  } catch (e) { finish({ ok: false, reason: String(e) }); }
})
"""


AD_SHARE_UT_JS = """
([shareId, opType, extra]) => new Promise((resolve) => {
  const W = document.getElementById('game-iframe').contentWindow, G = W.G;
  const em = (e) => {
    if (!e) return '未知错误';
    if (typeof e === 'string') return e;
    if (e.msg) return String(e.msg);
    if (e.message) return String(e.message);
    try { return Object.keys(e).map(k => k + '=' + String(e[k])).join(','); } catch (_) { return String(e); }
  };
  if (!G || !G.UT || typeof G.UT.share !== 'function') {
    return resolve(JSON.stringify({ ok: false, reason: 'UT.share 不可用' }));
  }
  // 浏览器端没有激励视频：把 SDK 的 loadVideo/playVideo 模拟成功，UT.share 才会走到领取。
  // 各调用方可能已自己注入 mock，这里按「只包一层」的方式兜底，重复调用不会叠加。
  const sdk = G.sdk;
  if (sdk && typeof sdk.run === 'function') {
    if (!W.__adShareSdkOrig) W.__adShareSdkOrig = sdk.run;
    if (!W.__adShareSdkMock) {
      W.__adShareSdkMock = function (name, o, cb) {
        if (name === 'loadVideo' || name === 'playVideo') {
          setTimeout(() => { try { cb && cb(null, {}); } catch (e) {} }, 300);
          return;
        }
        return W.__adShareSdkOrig.apply(this, arguments);
      };
    }
    if (sdk.run !== W.__adShareSdkMock) sdk.run = W.__adShareSdkMock;
  }
  const opt = Object.assign({}, extra || {}, { opType: opType });
  let done = false;
  const finish = (v) => { if (!done) { done = true; resolve(JSON.stringify(v)); } };
  // loadVideo/playVideo 由调用方预先注入的 SDK mock 直接回调成功，正常 1 秒内领取完成；
  // 留足「等待重连领取」的余量，超时按失败处理，避免卡住整轮挂机。
  setTimeout(() => finish({ ok: false, reason: '领取超时' }), 25000);
  try {
    G.UT.share(shareId, opt,
      () => finish({ ok: true }),
      null,
      (e) => finish({ ok: false, reason: em(e) }));
  } catch (e) { finish({ ok: false, reason: String(e) }); }
})
"""


# 广告领取被服务端拒绝（5201）：PC 浏览器没有激励视频，服务端要求真实广告凭证，
# 冷却期内所有广告领取（含弹窗兜底）直接跳过，避免反复建单、等待和触发频控。
AD_DENY_COOLDOWN = float(os.environ.get("GAME_BOT_AD_DENY_SEC", 1800))
_ad_block_until = 0.0


def ad_blocked() -> bool:
    """当前是否处于广告领取冷却（服务端 5201）"""
    return time.time() < _ad_block_until


def _ad_share_result(res: dict) -> dict:
    """记录 5201 并进入冷却；首次命中只打一条日志"""
    global _ad_block_until
    if not res.get("ok") and "5201" in str(res.get("reason") or ""):
        first = not ad_blocked()
        _ad_block_until = time.time() + AD_DENY_COOLDOWN
        if first:
            log(f"[广告] 领取被服务端拒绝（5201）：PC 端没有激励视频凭证，"
                f"{int(AD_DENY_COOLDOWN // 60)} 分钟内不再尝试广告领取；"
                f"广告可改用手机领取，或使用免广告特权", mod="广告")
        res = dict(res)
        res["cooling"] = True
    return res


def ad_share(page, share_id, op_type=1, delay=True, extra=None) -> dict:
    """完整广告领奖：建单 → 模拟广告时长（15~20 秒）→ 领取，返回 {ok, reason}

    extra 用于补充建单 ext：商城礼包（shareId=8）要求带 `id`（c_shop_giftbag 的 shopId），
    否则服务端回「配置错误」。
    """
    if ad_blocked():
        return {"ok": False, "cooling": True, "reason": "广告领取冷却中（服务端 5201）"}
    r = json.loads(page.evaluate(AD_SHARE_ORDER_JS, [share_id, op_type, extra or {}]) or "{}")
    if r.get("fallback") == "ut":
        # 新客户端没有建单接口：交给游戏自己的 UT.share（loadVideo/playVideo mock → gs.usr.share）
        _wait_ut_share_gap(page)
        return _ad_share_result(json.loads(page.evaluate(
            AD_SHARE_UT_JS, [share_id, op_type, extra or {}]) or "{}"))
    if not r.get("ok"):
        return _ad_share_result({"ok": False, "reason": r.get("reason") or "建单失败"})
    if delay:
        ad_delay(page)
    return _ad_share_result(json.loads(
        page.evaluate(AD_SHARE_CLAIM_JS, [share_id, op_type]) or "{}"))


_UT_SHARE_AT = 0.0   # 上次 UT.share 发起时间：游戏内有 1 秒并发保护，太近会被静默丢弃


def _wait_ut_share_gap(page) -> None:
    global _UT_SHARE_AT
    gap = 1.2 - (time.time() - _UT_SHARE_AT)
    if gap > 0:
        page.wait_for_timeout(int(gap * 1000))
    _UT_SHARE_AT = time.time()


def ensure_console_tab(ctx) -> None:
    """补开控制台标签页：Chrome 重启后原来的 localhost:8642 标签页不会保留。

    只在控制台服务已启动时打开，避免留一个连不上的错误页；
    新标签页默认会抢到前台，调用方随后把游戏页切回来。
    """
    try:
        if any(is_console_page(p.url) for p in ctx.pages):
            return
        if not console_ready():
            log(f"控制台未运行（{CONSOLE_URL}），先执行 ./run.sh web")
            return
        # 探测期间桌面脚本可能已经开过标签页，开之前再确认一次，避免重复
        if any(is_console_page(p.url) for p in ctx.pages):
            return
        tab = ctx.new_page()
        tab.goto(f"{CONSOLE_URL}/", wait_until="domcontentloaded", timeout=20000)
        log(f"已打开控制台页面 {CONSOLE_URL}")
    except Exception as e:
        log(f"打开控制台页面失败：{e!r}")


def connect():
    pw = sync_playwright().start()
    try:
        browser = pw.chromium.connect_over_cdp(CDP_URL, timeout=CDP_TIMEOUT_MS)
        ctx = browser.contexts[0]
        pages = [p for p in ctx.pages if PAGE_KEYWORD in p.url]
        if not pages:
            # 标签页被关掉/游戏窗口退出：直接重开一个游戏页
            page = ctx.new_page()
            page.goto(GAME_URL, wait_until="domcontentloaded", timeout=60000)
            pages = [page]
        ensure_console_tab(ctx)
        # 串行化：历史残留的游戏页/控制台页一并关掉，只留本次要用的这一个
        prune_pages(ctx, keep=pages[0])
        try:
            # 会话恢复出来的标签页可能仍在后台，Chrome 会降频定时器/渲染，必须切到前台
            pages[0].bring_to_front()
        except Exception:
            pass
        attach(pages[0])
        return pw, browser, pages[0]
    except Exception:
        # 连接失败必须回收 playwright，否则下次 start() 会报 asyncio loop 错误
        try:
            pw.stop()
        except Exception:
            pass
        raise


def launch_chrome(wait: float = 20.0) -> bool:
    """调试端口不通时拉起 Chrome（独立配置目录，登录态保留），并等端口就绪"""
    chrome = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    if not Path(chrome).exists():
        log("找不到 Google Chrome，无法自动拉起")
        return False
    try:
        PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        log(f"创建 Chrome 配置目录失败：{e!r}")
        return False
    try:
        subprocess.Popen(
            [chrome,
             f"--remote-debugging-port={DEBUG_PORT}",
             f"--user-data-dir={PROFILE_DIR}",
             "--no-first-run", "--no-default-browser-check",
             # 不下载 Chrome 端侧 AI 模型（OptGuideOnDeviceModel，约 4G）
             # 同时禁用窗口被遮挡时的渲染降频：游戏窗口在后台/被遮挡时 Cocos 会掉帧，
             # 加载和进场会慢好几倍（这是启动慢的主因之一）
             "--disable-features=OptimizationGuideModelDownloading,"
             "CalculateNativeWinOcclusion,IntensiveWakeUpThrottling",
             "--disable-background-timer-throttling",
             "--disable-backgrounding-occluded-windows",
             "--disable-renderer-backgrounding",
             # 游戏资源约 300MB，默认磁盘缓存装不下会反复重新下载
             "--disk-cache-size=1073741824",
             # 不要 --restore-last-session：它会把上次留在配置目录里的标签页
             # （花园管家控制台 localhost:8642 等）一并恢复出来，重启几次就叠出多份；
             # 游戏页由 connect()/restart_browser 显式打开，控制台标签页由
             # ensure_console_tab() 单独补开，不需要还原现场
             ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
    except Exception as e:
        log(f"拉起 Chrome 失败：{e!r}")
        return False
    end = time.time() + wait
    while time.time() < end:
        if cdp_ready(0.5):
            log(f"Chrome 已就绪（调试端口 {DEBUG_PORT}，配置目录 {PROFILE_DIR}）")
            return True
        time.sleep(0.5)
    log(f"Chrome 启动后 {int(wait)}s 内调试端口仍未就绪，请检查 {PROFILE_DIR}")
    return False


def ensure_chrome() -> bool:
    """调试端口不可用时拉起 Chrome；60s 内最多真正拉起一次，已经在跑就直接返回"""
    if cdp_ready(0.5):
        return True
    if time.time() - _last_launch[0] < 60:
        return False
    _last_launch[0] = time.time()
    log("调试端口未就绪，启动 Chrome（游戏专用配置目录）…")
    return launch_chrome()


class Session:
    """持有 CDP 连接；页面/浏览器失效时自动重连，保证循环不退出"""

    def __init__(self):
        self.pw = None
        self.browser = None
        self.page = None

    def reset(self):
        try:
            if self.pw:
                self.pw.stop()
        except Exception:
            pass
        self.pw = self.browser = self.page = None

    def open(self):
        self.reset()
        try:
            self.pw, self.browser, self.page = connect()
        except Exception:
            # Chrome 被关掉/崩溃：重连期间顺带把它拉起来，不能只在首次启动时试一次
            ensure_chrome()
            raise
        return self.page

    def alive(self) -> bool:
        if not self.page or self.page.is_closed():
            return False
        try:
            self.page.evaluate("1")
            return True
        except Exception:
            return False

    def ensure(self):
        if self.alive():
            if PAGE_KEYWORD in self.page.url:
                return self.page
            # 标签页被导航到别处：拉回游戏页
            log("当前标签页不在游戏页，导航回游戏…", mod="自愈")
            try:
                self.page.goto(GAME_URL, wait_until="domcontentloaded", timeout=60000)
                return self.page
            except Exception:
                pass
        log("CDP 连接失效，正在重连…", mod="自愈")
        return self.open()


def click_fullscreen(page, quiet: bool = False) -> bool:
    """点「全屏」：先找页面 DOM，再找游戏内 Cocos 按钮（真实鼠标点击，保证用户手势）"""
    def say(msg):
        if not quiet:
            log(msg)

    try:
        if page.evaluate(FULLSCREEN_STATE_JS):
            say("已是全屏状态，跳过")
            return True
    except Exception:
        pass

    for frame in page.frames:
        try:
            el = frame.evaluate_handle(FULLSCREEN_DOM_JS).as_element()
        except Exception:
            continue
        if el and el.is_visible():
            try:
                el.click(timeout=800)
                say("已点击「全屏」")
                return True
            except Exception:
                # 真实点击超时（元素被遮挡/页面正在切换）时退回脚本点击，避免每次白等 3 秒
                try:
                    el.evaluate("e => e.click()")
                    say("已点击「全屏」（脚本）")
                    return True
                except Exception:
                    pass

    try:
        pos = page.evaluate(FULLSCREEN_NODE_JS)
    except Exception:
        pos = {}
    if not pos.get("ok"):
        say(f"没找到「全屏」按钮（{pos.get('reason') or '页面无此元素'}）")
        return False
    try:
        iframe_el = page.query_selector("#game-iframe")
        if iframe_el is None:
            # /web/ 版没有 #game-iframe：桥里记下的顶层承载 iframe 同样能接点击坐标
            iframe_el = page.evaluate_handle("() => window.__gkHost || null").as_element()
        if iframe_el:
            iframe_el.click(position={"x": float(pos["x"]), "y": float(pos["y"])})
        else:
            page.mouse.click(float(pos["x"]), float(pos["y"]))
        say(f"已点击游戏内「全屏」（{pos.get('name')} / {pos.get('label') or '无文案'}）")
        return True
    except Exception as e:
        say(f"点击游戏内「全屏」失败：{e!r}")
        return False


def dedupe_home(page, quiet: bool = False) -> int:
    """清掉重复的 PHomeScene 副本：多份同名场景会让 cc.find 命中旧副本，点什么都打偏"""
    try:
        res = page.evaluate(DEDUPE_HOME_JS) or {}
    except Exception:
        return 0
    renamed = res.get("renamed") or []
    if renamed and not quiet:
        log(f"发现 {res.get('total')} 个 PHomeScene，已把 {len(renamed)} 个旧副本改名隔离",
            mod="自愈")
    return len(renamed)


def tap_enter(page) -> bool:
    """进入界面点一次「开始游戏」；全局 120s 冷却，避免重复压入 PHomeScene"""
    now = time.time()
    if now - _last_enter_tap[0] <= 120:
        return False
    try:
        ok = bool((page.evaluate(TAP_ENTER_JS) or {}).get("ok"))
    except Exception:
        return False
    if ok:
        _last_enter_tap[0] = now
    return ok


def wait_home(page, seconds: float = 0, verbose: bool = False) -> bool:
    """等到进入花园主场景：点「全屏」和「开始游戏」，然后耐心等下载"""
    end = time.time() + seconds
    fullscreen_done = False
    fs_tries = 0
    while True:
        try:
            st = page.evaluate(PLAY_STATE_JS)
        except Exception:
            st = {}
        if st.get("home"):
            if not fullscreen_done:
                click_fullscreen(page, quiet=not verbose)
            dedupe_home(page, quiet=not verbose)
            return True
        now = time.time()
        # 游戏还在加载（cc 未就绪 / iframe 未出现）时点全屏没有意义：
        # 旧逻辑会连续点 4 次、每次白等 8 秒，启动凭空慢 30 秒
        if not fullscreen_done and fs_tries < 2 and st.get("cc"):
            fs_tries += 1
            if click_fullscreen(page, quiet=not verbose):
                fullscreen_done = True
                page.wait_for_timeout(800)
                continue
        # 每次进入流程最多点一次「开始游戏」：点第二下会再压入一个 PHomeScene
        # （旧副本贴图残缺、还保留触摸）。但若上一次点击没生效、界面仍停在进入页，
        # 冷却结束后必须允许重点，否则会一直卡在开始界面。
        if st.get("enter") and not st.get("loading"):
            if tap_enter(page) and verbose:
                log("已点击「开始游戏」")
        if now >= end or STOP:
            return False
        sleep(4)


DETACH_WAIT_SEC = 30.0      # 断开等待法单次等待（开机/顶号共用），最坏 3 次 = 90s
DETACH_WAIT_TRIES = 3


def boot_wait_home(sess, page, wait_sec: float = DETACH_WAIT_SEC,
                   tries: int = DETACH_WAIT_TRIES):
    """开机冷启动：先等游戏自己进主界面，再开始检测，不在加载期间打扰它。

    只读探测一次 → 没进主场景就断开连接（相当于点「停止」）→ 等 wait_sec → 重连再探测。
    探测到「进入界面且未在加载」时立刻交回调用方（该点「开始游戏」就点），不再空等。
    返回已进入主场景的 page；需要走正常启动流程时返回 None。
    """
    _logged = {"err": False, "frames": False}

    def probe(p):
        try:
            st = p.evaluate(PLAY_STATE_JS) or {}
        except Exception as e:
            st = {"err": repr(e)}
        # 探测失败要能在日志里看到原因，否则只有「未进主界面」没法定位
        if st.get("err") and not _logged["err"]:
            _logged["err"] = True
            log(f"页面探测异常：{st.get('err')}；iframe={st.get('frames')}", mod="启动")
        return st

    st = probe(page)
    if st.get("home"):
        log("游戏已在主界面，开始检测", mod="启动")
        return page
    if st.get("enter") and not st.get("loading"):
        log("游戏已到进入界面，交回启动流程点「开始游戏」", mod="启动")
        return None
    if st.get("cc") and not st.get("g"):
        # 引擎加载完但游戏逻辑没初始化（开机冷启动常见），断开等待没用，交回主循环重载
        log("游戏引擎已加载但游戏逻辑未初始化，交回主流程重载", mod="启动")
        return None
    for i in range(1, tries + 1):
        log(f"游戏尚未进入主界面，断开等待 {wait_sec:.0f}s 后再探测（{i}/{tries}）", mod="启动")
        sess.reset()                 # 相当于点「停止」：加载期间不去抢页面
        sleep(wait_sec)
        if STOP:
            return None
        try:
            page = sess.ensure()
        except Exception as e:
            log(f"等待期间重连异常：{e!r}", mod="启动")
            return None
        st = probe(page)
        if st.get("home"):
            log(f"等待 {i} 次后游戏已进主界面，开始检测", mod="启动")
            return page
        if st.get("enter") and not st.get("loading"):
            log("游戏已到进入界面，交回启动流程点「开始游戏」", mod="启动")
            return None
    log(f"等待 {tries} 次（{wait_sec:.0f}s/次）仍未进主界面，转正常启动流程", mod="启动")
    if not _logged["frames"]:
        _logged["frames"] = True
        log(f"启动探测详细状态：{st}", mod="启动")
    return None


def iframe_ready(page) -> bool:
    """游戏 iframe 是否已经挂上：游戏包还在下载时页面只有外层壳，没有 #game-iframe"""
    try:
        return bool(page.evaluate(PLAY_STATE_JS).get("iframe"))
    except Exception:
        return False


def wait_iframe(page, seconds: float = 120) -> bool:
    """等 #game-iframe 出现（游戏包下载需要时间，实测几十秒）"""
    end = time.time() + seconds
    while not STOP and time.time() < end:
        if iframe_ready(page):
            return True
        sleep(3)
    return iframe_ready(page)


def recover(page) -> bool:
    """游戏会话/iframe 挂死时的自愈：重载页面 → 等 game-iframe → 点开始游戏 → 等主场景"""
    log("尝试自动恢复游戏页面（重载）…", mod="自愈")
    _last_enter_tap[0] = 0.0      # 新页面允许重新点「开始游戏」
    for attempt in (1, 2):
        # 用 commit：回头页面的子资源可能长期不结束，等 domcontentloaded 会白白卡住；
        # 旧版 Playwright（macOS 10.15 只能用 1.22）不支持 commit，退回 domcontentloaded
        for wait_until in ("commit", "domcontentloaded"):
            try:
                page.reload(wait_until=wait_until, timeout=30000)
                break
            except Exception as e:
                log(f"reload({wait_until}) 异常：{e!r}", mod="自愈")
        if not wait_iframe(page, 150):
            log("重载后 game-iframe 仍未出现，重新打开游戏页", mod="自愈")
            for wait_until in ("commit", "domcontentloaded"):
                try:
                    page.goto(GAME_URL, wait_until=wait_until, timeout=30000)
                    break
                except Exception as e:
                    log(f"goto({wait_until}) 异常：{e!r}", mod="自愈")
            if not wait_iframe(page, 180):
                log(f"第 {attempt} 次恢复仍未拿到 game-iframe", mod="自愈")
                continue
        if wait_home(page, 600):      # 首次加载可能很慢（平台下载 + 预加载），给足 10 分钟
            log("游戏页面已恢复，回到花园主场景", mod="自愈")
            return True
    log("自动恢复未成功，下一轮继续重试", mod="自愈")
    return False


def relogin(page) -> bool:
    """顶号后的快速重登：复用当前 Chrome（登录态仍在），重新打开游戏页并回到主场景。

    不做整页重载的反复尝试，也不杀浏览器；只有在快速重登失败时才由调用方回退
    restart_browser。整个过程不触碰任何账号安全校验，也不改变服务端多设备互斥规则。
    """
    log("顶号恢复：复用当前 Chrome 重新打开游戏页…", mod="自愈")
    _last_enter_tap[0] = 0.0
    for attempt in (1, 2):
        for wait_until in ("commit", "domcontentloaded"):
            try:
                page.goto(GAME_URL, wait_until=wait_until, timeout=20000)
                break
            except Exception as e:
                log(f"快速重登 goto({wait_until}) 异常：{e!r}", mod="自愈")
        if not wait_iframe(page, 90):
            log(f"快速重登第 {attempt} 次未拿到 game-iframe", mod="自愈")
            continue
        if wait_home(page, 180):
            log("顶号恢复：已重新登录并回到花园主场景", mod="自愈")
            return True
        log(f"快速重登第 {attempt} 次未回到主场景", mod="自愈")
    return False


def kill_chrome(wait: float = 10.0) -> None:
    """结束本程序专用 Chrome（按配置目录匹配，不碰用户日常浏览器）"""
    key = f"user-data-dir={PROFILE_DIR}"
    try:
        subprocess.run(["pkill", "-f", key], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=5)
    except Exception as e:
        log(f"结束 Chrome 失败：{e!r}", mod="自愈")
    end = time.time() + wait
    while time.time() < end and cdp_ready(0.3):
        time.sleep(0.3)


def restart_browser(sess):
    """游戏请求层持续无回包（会话挂死）时自愈：杀掉 Chrome 重开，再等回到主场景"""
    log("重启 Chrome（游戏专用配置目录）…", mod="自愈")
    kill_chrome()
    try:
        sess.reset()          # 先断开旧 CDP 连接，避免连到正在退出的进程
    except Exception:
        pass
    if not launch_chrome(wait=30):
        log("Chrome 重启失败，下一轮再试", mod="自愈")
        return None
    try:
        page = sess.open()
    except Exception as e:
        log(f"Chrome 重启后连接失败：{e!r}", mod="自愈")
        return None
    # 新开的浏览器可能落在空白页/旧现场，这里强制重新打开游戏页，保证是一次干净的启动流程
    try:
        page.goto(GAME_URL, wait_until="commit", timeout=60000)
    except Exception as e:
        log(f"Chrome 重启后重新打开游戏页失败：{e!r}", mod="自愈")
    _last_enter_tap[0] = 0.0
    if not wait_iframe(page, 240):
        log("Chrome 重启后 game-iframe 未出现，下一轮继续", mod="自愈")
        return None
    if not wait_home(page, 600):
        log("Chrome 重启后未回到花园主场景，下一轮继续", mod="自愈")
        return None
    log("Chrome 已重启，游戏页面已恢复", mod="自愈")
    return page


def sleep(seconds: float) -> None:
    """可被停止信号打断的 sleep"""
    end = time.time() + seconds
    while not STOP and time.time() < end:
        time.sleep(min(0.5, max(0, end - time.time())))


AD_DELAY_MIN, AD_DELAY_MAX = 15.0, 20.0


def ad_delay(page=None, lo: float = AD_DELAY_MIN, hi: float = AD_DELAY_MAX) -> float:
    """触发广告后随机等 15~20 秒再领奖，模拟真实激励视频时长。

    服务端会比对「领奖请求」与「广告播放记录」的时间差，点开就领会被判成使用第三方工具。
    等待期间每 500ms 检查一次停止信号，STOP 时立即返回。
    """
    sec = random.uniform(lo, hi)
    log(f"广告播放模拟：等待 {sec:.1f}s（模拟真实激励视频）", mod="广告")
    # 计时从日志之后开始：写日志本身有近 1 秒 IO，不能算进广告时长
    t0 = time.time()
    end = t0 + sec
    while not STOP and time.time() < end:
        left = end - time.time()
        if page is not None:
            try:
                page.wait_for_timeout(max(1, min(250, int(left * 1000))))
                continue
            except Exception:
                page = None      # 页面已失效：退回纯等待，别把广告流程拖挂
                continue
        sleep(max(0.01, min(0.25, left)))
    return time.time() - t0


def connect_with_retry(sess: Session, retry: float = 2.0):
    """首次连接允许无限重试（Chrome 没开/游戏页没开时不退出）；端口不通时反复尝试拉起 Chrome"""
    bad = 0   # 端口能连上、但 CDP 会话建不起来的连续次数
    first_bad_at = 0.0
    while not STOP:
        try:
            return sess.open()
        except Exception as e:
            log(f"连接 CDP 失败：{e!r}", mod="自愈")
            bad += 1
            if cdp_ready(2):
                # 端口活着但会话建不起来：Chrome 在加载游戏时 IO 很忙，ws 握手会排队，
                # 保存配置/重启挂机后立刻重连时很常见。以前 2 次失败就杀浏览器，
                # 结果把好好的 Chrome 重启掉、游戏页重载 30~60s。这里改成先耐心重试：
                # 连续失败且持续 90s 以上才认为浏览器进程真挂了。
                if not first_bad_at:
                    first_bad_at = time.time()
                waited = time.time() - first_bad_at
                if bad >= 6 and waited >= 90:
                    log("调试端口可连但会话持续创建失败，重启 Chrome", mod="自愈")
                    kill_chrome()
                    bad = 0
                    first_bad_at = 0.0
                    launch_chrome()
                    continue
                log(f"{int(retry)}s 后重试连接（端口正常，游戏可能正在加载，已等 {int(waited)}s）", mod="自愈")
                sleep(min(max(retry, 2.0), 5.0))
                continue
            bad = 0
            first_bad_at = 0.0
            if ensure_chrome():
                continue
            log(f"{int(retry)}s 后重试连接", mod="自愈")
            sleep(retry)
    raise SystemExit(0)


def beat() -> None:
    """主循环/长任务主动上报心跳（避免长时间正常任务被误判断为卡死）"""
    PROGRESS[0] = time.time()


def enter_module(name: str) -> None:
    """标记当前正在执行的模块，供看门线程判断是哪个模块卡住"""
    with _HEALTH_LOCK:
        _HEALTH["module"] = name
        _HEALTH["module_since"] = time.time()


def leave_module(name: str) -> None:
    with _HEALTH_LOCK:
        started = _HEALTH.get("module_since") or 0.0
        if started:
            _HEALTH["module_last"][name] = round(time.time() - started, 3)
        if _HEALTH.get("module") == name:
            _HEALTH["module"] = ""
            _HEALTH["module_since"] = 0.0


def run_module(name: str, fn, *args, **kwargs):
    """在模块心跳包裹下执行函数；异常照常向上抛，由主循环统一自愈

    风控停机（STOP 已置真）后不再启动新模块：一次 code=5000 之后，本轮剩下的
    顾客单/花架/居民单等写操作必须全部让开，否则会在锁号边缘继续发请求。
    """
    if STOP:
        return 0
    enter_module(name)
    try:
        return fn(*args, **kwargs)
    finally:
        leave_module(name)


def request_browser_restart(reason: str) -> None:
    """健康监控向主循环请求一次浏览器重启（主线程才能安全操作 Playwright）"""
    _RESTART_REQ[0] = time.time()
    _RESTART_REQ[1] = reason


def take_restart_request(max_age: float = 120.0):
    """取出重启请求；超时的陈旧请求自动丢弃"""
    if not _RESTART_REQ[0]:
        return None
    if time.time() - _RESTART_REQ[0] > max_age:
        _RESTART_REQ[0] = 0.0
        return None
    reason = _RESTART_REQ[1] or "健康监控请求"
    _RESTART_REQ[0] = 0.0
    _RESTART_REQ[1] = ""
    return reason


def _cpu_seconds() -> float:
    if not resource:
        return 0.0
    ru = resource.getrusage(resource.RUSAGE_SELF)
    return float(ru.ru_utime + ru.ru_stime)


def _rss_mb() -> float:
    """当前进程常驻内存 MB（优先 ps，失败时退回 resource 峰值）"""
    try:
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(os.getpid())],
                             capture_output=True, text=True, timeout=3)
        kb = float((out.stdout or "0").strip() or 0)
        if kb > 0:
            return kb / 1024.0
    except Exception:
        pass
    if resource:
        ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return ru / (1024.0 * 1024.0) if sys.platform == "darwin" else ru / 1024.0
    return 0.0


def _chrome_rss_mb() -> float:
    """本程序专用 Chrome 全部进程的常驻内存合计 MB（按配置目录匹配，不统计日常浏览器）"""
    key = f"user-data-dir={PROFILE_DIR}"
    total_kb = 0.0
    try:
        out = subprocess.run(["ps", "-axo", "rss=,args="], capture_output=True,
                             text=True, timeout=5)
        for line in (out.stdout or "").splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or key not in parts[1]:
                continue
            try:
                total_kb += float(parts[0])
            except ValueError:
                continue
    except Exception:
        return 0.0
    return total_kb / 1024.0


def _swap_used_mb():
    """系统 swap 已用量 MB；取不到时返回 None（此时按有压力处理，保持旧行为）"""
    try:
        out = subprocess.run(["sysctl", "-n", "vm.swapusage"], capture_output=True,
                             text=True, timeout=3)
        m = re.search(r"used = ([0-9.]+)([MG])", out.stdout or "")
        if not m:
            return None
        val = float(m.group(1))
        return val * 1024.0 if m.group(2) == "G" else val
    except Exception:
        return None


def _write_health(rss_mb: float, cpu_pct: float, swap_mb=None) -> None:
    with _HEALTH_LOCK:
        module = _HEALTH["module"]
        module_elapsed = round(time.time() - _HEALTH["module_since"], 1) \
            if _HEALTH["module_since"] else 0.0
        module_last = dict(_HEALTH["module_last"])
    data = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "round_age": round(time.time() - PROGRESS[0], 1),
        "current_module": module,
        "module_elapsed": module_elapsed,
        "module_last": module_last,
        "rss_mb": round(rss_mb, 1),
        "swap_mb": round(swap_mb, 1) if swap_mb is not None else None,
        "cpu_pct": round(cpu_pct, 1),
        "rqst_fails": rqst_fails(),
    }
    try:
        LOG_DIR.mkdir(exist_ok=True)
        tmp = HEALTH_FILE.with_name(HEALTH_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        os.replace(tmp, HEALTH_FILE)
    except OSError:
        pass
    # 分钟级留一条内存轨迹：告警日志只在超阈值时才写，平时没有基线，
    # 事后没法判断"多少 MB 开始出问题"，这里补上（文件超长自动裁剪）
    minute = time.strftime("%Y-%m-%d %H:%M")
    if minute != _MEM_HIST["minute"]:
        _MEM_HIST["minute"] = minute
        try:
            with open(MEM_HISTORY, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": minute, "rss": round(rss_mb, 1),
                                    "swap": round(swap_mb, 1) if swap_mb is not None else None,
                                    "cpu": round(cpu_pct, 1)}, ensure_ascii=False) + "\n")
            _MEM_HIST["count"] += 1
            if _MEM_HIST["count"] % 500 == 0:
                _trim_mem_history()
        except OSError:
            pass


def _trim_mem_history(keep: int = 3000) -> None:
    """内存轨迹只留最近 keep 条，避免长期跑下来无限增长"""
    try:
        lines = MEM_HISTORY.read_text(encoding="utf-8").splitlines()
        if len(lines) > keep:
            MEM_HISTORY.write_text("\n".join(lines[-keep:]) + "\n", encoding="utf-8")
    except OSError:
        pass


def stall_watch() -> None:
    """健康监控线程入口：单次检测异常绝不让监控线程退出。"""
    while True:
        try:
            _health_loop()
        except Exception as e:
            log(f"健康监控线程异常：{e!r}，5 秒后继续", mod="健康监控")
            time.sleep(5)


def _health_loop() -> None:
    """独立线程盯盘（多维僵死检测）：

    1. 主循环心跳超时：超过 STALL_WARN 告警，超过 STALL_LIMIT 主动退出等 run.sh 重启；
    2. 模块心跳：当前模块执行超过 MODULE_WARN 时告警，便于定位卡死模块；
    3. 资源指标：内存/CPU 异常告警；内存连续超线且系统确实在换页时才重启浏览器；
    4. 定期写出 logs/health_state.json，供外部监控查看。
    """
    last_cpu_ts = time.time()
    last_cpu_val = _cpu_seconds()
    cpu_high = 0
    mem_high = 0
    last_mod_alert = 0.0
    last_stall_alert = 0.0
    last_mem_alert = 0.0
    last_mem_restart = 0.0
    last_gc = 0.0
    last_cpu_alert = 0.0
    last_health_write = 0.0
    while True:
        time.sleep(15)
        now = time.time()
        idle = now - PROGRESS[0]
        with _HEALTH_LOCK:
            module = _HEALTH["module"]
            module_elapsed = now - _HEALTH["module_since"] if _HEALTH["module_since"] else 0.0

        # 模块级卡住：先告警，不直接退出，给模块自身超时和主循环自愈留时间
        if module and module_elapsed > MODULE_WARN and now - last_mod_alert > 300:
            last_mod_alert = now
            log(f"模块「{module}」已执行 {int(module_elapsed)} 秒仍未结束，疑似阻塞",
                mod="健康监控")

        # 主循环长时间无推进
        if idle > STALL_WARN and now - last_stall_alert > 300:
            last_stall_alert = now
            cur = f"（当前模块：{module}，已 {int(module_elapsed)} 秒）" if module else ""
            log(f"主循环已 {int(idle)} 秒没有推进{cur}，继续观察，达到 "
                f"{int(STALL_LIMIT)} 秒将强制重启", mod="健康监控")

        # 资源指标
        proc_mb = _rss_mb()
        chrome_mb = _chrome_rss_mb()
        rss = proc_mb + chrome_mb
        cpu_now = _cpu_seconds()
        elapsed = max(0.1, now - last_cpu_ts)
        cpu_pct = max(0.0, (cpu_now - last_cpu_val) / elapsed * 100.0 / (os.cpu_count() or 1))
        last_cpu_ts, last_cpu_val = now, cpu_now

        # 程序自身占内存才做 GC；Chrome 的占用只能靠重启浏览器释放
        if proc_mb >= PROC_GC_MB and now - last_gc > 600:
            last_gc = now
            log(f"程序自身内存 {proc_mb:.0f}MB 超过 {PROC_GC_MB:.0f}MB，执行一次 GC",
                mod="健康监控")
            gc.collect()
        if rss >= MEM_ALERT_MB and now - last_mem_alert > 1800:
            last_mem_alert = now
            log(f"内存占用 {rss:.0f}MB（程序 {proc_mb:.0f}MB + Chrome {chrome_mb:.0f}MB），"
                f"超过告警阈值 {MEM_ALERT_MB:.0f}MB；连续 3 次超过 "
                f"{MEM_RESTART_MB:.0f}MB 且系统在换页时会重启浏览器", mod="健康监控")

        swap_mb = _swap_used_mb()
        if rss >= MEM_RESTART_MB:
            mem_high += 1
        else:
            mem_high = 0
        # 系统内存有富余时（swap 未明显增长）不重启，避免白白中断游戏；
        # 超过绝对上限则无条件重启，防止 Chrome 真的失控
        swap_pressure = swap_mb is None or swap_mb >= SWAP_RESTART_MB
        if ((mem_high >= 3 and swap_pressure) or rss >= MEM_RESTART_HARD_MB) \
                and now - last_mem_restart > 1800:
            last_mem_restart = now
            mem_high = 0
            swap_txt = f"，系统 swap {swap_mb:.0f}MB" if swap_mb is not None else ""
            log(f"内存占用 {rss:.0f}MB（程序 {proc_mb:.0f}MB + Chrome {chrome_mb:.0f}MB{swap_txt}），"
                f"超过重启阈值 {MEM_RESTART_MB:.0f}MB，请求重启浏览器释放内存", mod="健康监控")
            request_browser_restart(f"内存占用 {rss:.0f}MB")

        if cpu_pct >= CPU_ALERT:
            cpu_high += 1
        else:
            cpu_high = 0
        if cpu_high >= 4 and now - last_cpu_alert > 600:
            last_cpu_alert = now
            log(f"进程 CPU 持续 {cpu_high * 15} 秒超过 {CPU_ALERT:.0f}%，"
                f"当前 {cpu_pct:.0f}%，请关注是否存在死循环", mod="健康监控")

        if now - last_health_write >= 15:
            last_health_write = now
            _write_health(rss, cpu_pct, swap_mb)

        # 硬僵死：进程已无法自行恢复，杀掉浏览器后退出，由 run.sh 拉起全新进程
        if idle > STALL_LIMIT:
            log(f"已 {int(idle)} 秒没有完成一轮（请求挂死或系统休眠），"
                "杀掉 Chrome 并退出等待重启", mod="健康监控")
            try:
                kill_chrome(wait=5)
            except Exception:
                pass
            os._exit(3)
