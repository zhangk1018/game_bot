"""公共基础设施：日志、CDP 连接、场景切换、进程看护。

各功能模块只依赖这里，不互相依赖，便于单独阅读和调试。
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from playwright.sync_api import sync_playwright

CDP_URL = "http://127.0.0.1:9222"
# 连接 CDP 的超时：默认 180s 太长，浏览器半死时会把「启动」拖成几分钟毫无反应；
# 20s 内连不上就当作失败，连续失败后由 connect_with_retry 杀掉 Chrome 重开
CDP_TIMEOUT_MS = int(os.environ.get("GAME_BOT_CDP_TIMEOUT_MS", "20000"))
DEBUG_PORT = 9222
PAGE_KEYWORD = "xjskp"
GAME_URL = "https://www.wanyiwan.top/game/xjskp"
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
  const f = document.getElementById('game-iframe');
  if (!f || !f.contentWindow || !f.contentWindow.cc) return { iframe: !!f, cc: false };
  const cc = f.contentWindow.cc;
  const shell = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell');
  const home = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell/PHomeScene');
  const disp = 'Canvas/root/safeRoot/uiStage/contentSceneShell/contentScene/tray_display/';
  const enter = cc.find(disp + 'module_IndexEnter');
  const loading = cc.find(disp + 'module_IndexLoading');
  // shell=false 表示还停在预加载画面（游戏场景根都没建出来），用于判定加载卡死
  return { iframe: true, cc: true, shell: !!shell, home: !!home,
           enter: !!enter, loading: !!loading };
}
"""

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


def log(msg: str, mod: str | None = None) -> None:
    """写一条运行日志。

    格式：[HH:MM:SS] [模块名] 正文
    mod 为空时按调用方源文件自动归属；跨模块业务日志传 mod 显式指定。
    """
    module = mod or _caller_module()
    line = f"[{datetime.now():%H:%M:%S}] [{module}] {msg}"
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
        try:
            # 会话恢复出来的标签页可能仍在后台，Chrome 会降频定时器/渲染，必须切到前台
            pages[0].bring_to_front()
        except Exception:
            pass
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
             # 游戏页由 connect()/restart_browser 显式打开，不需要还原现场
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


def connect_with_retry(sess: Session, retry: float = 2.0):
    """首次连接允许无限重试（Chrome 没开/游戏页没开时不退出）；端口不通时反复尝试拉起 Chrome"""
    bad = 0   # 端口能连上、但 CDP 会话建不起来的连续次数
    while not STOP:
        try:
            return sess.open()
        except Exception as e:
            log(f"连接 CDP 失败：{e!r}", mod="自愈")
            bad += 1
            if cdp_ready(2):
                # 端口活着但会话创建失败（常见于 Chrome 浏览器进程半死）：
                # 连续几次都这样就直接杀掉重开，否则会无限重试卡死
                if bad >= 2:
                    log("调试端口可连但会话创建失败，重启 Chrome", mod="自愈")
                    kill_chrome()
                    bad = 0
                    launch_chrome()
                    continue
                log(f"{int(retry)}s 后重试连接", mod="自愈")
                sleep(retry)
                continue
            bad = 0
            if ensure_chrome():
                continue
            log(f"{int(retry)}s 后重试连接", mod="自愈")
            sleep(retry)
    raise SystemExit(0)


def stall_watch() -> None:
    """独立线程盯盘：长时间没完成一轮（请求挂死 / 系统休眠）就主动退出，交给 run.sh 重启"""
    while True:
        time.sleep(15)
        idle = time.time() - PROGRESS[0]
        if idle > STALL_LIMIT:
            log(f"已 {int(idle)} 秒没有完成一轮（请求挂死或系统休眠），主动退出等待重启",
                mod="自愈")
            os._exit(3)
