"""手动统计：鲜花图鉴里「已拥有」的凡品 / 普品 / 珍品 / 华品 / 仙品花。

点击主页面左下角第一个「鲜花」按钮（btn_album），读取图鉴数据，
把已拥有的花写入 flower_stats.json，并给每朵花附上「每块地本轮已收」属性：
- 花等级 11~15：12 朵/块
- 花等级 16：16 朵/块
- 花等级 17~19：20 朵/块
- 花等级 20 及以上：25 朵/块

不属于自动挂机循环，需要时单独运行：
    python3 flower_stats.py
    ./run.sh stats
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import time
from datetime import datetime
from pathlib import Path

import core

STATS_FILE = Path(__file__).resolve().parent / "flower_stats.json"
BOT_PIDFILE = core.LOG_DIR / "game_auto.pid"
# 图鉴品质从低到高；对应花配置里的 color 1~5
QUALITY_ORDER = ("凡品", "普品", "珍品", "华品", "仙品")

# 按花等级分档：
# 11~15 级 = 12 朵/块，16 级 = 16 朵/块，17~19 级 = 20 朵/块，20 级及以上 = 25 朵/块。
# 按最低等级从高到低匹配；低于 11 级没有规则，留空。
PER_PLOT_TIERS = ((20, 25), (17, 20), (16, 16), (11, 12))

# 图鉴打开时可能挡路的临时弹窗；只关这些，避免误关玩家正在操作的界面
SAFE_POPUPS = ("ItemGetDlg", "ItemDetailsDlg", "OrderCustomerDlg",
               "OrderCustomerFinishDlg", "ActNoticeUnionDlg", "ActNoticeRealUnionDlg")

HOME_UI_STATE_JS = """
() => {
  const f = document.getElementById('game-iframe');
  const cc = f && f.contentWindow && f.contentWindow.cc;
  if (!cc) return { home: false, ui: false };
  const home = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell/PHomeScene');
  const ui = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell/PHomeScene/tray_display/module_HomeUI');
  return { home: !!home, ui: !!ui };
}
"""

ALBUM_OPEN_JS = """
() => {
  const f = document.getElementById('game-iframe');
  const shell = f && f.contentWindow && f.contentWindow.cc
    ? f.contentWindow.cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell') : null;
  if (!shell) return { open: false };
  return { open: shell.children.some(n => n.activeInHierarchy && n.name === 'PAlbumScene') };
}
"""

BTN_POS_JS = """
() => {
  const f = document.getElementById('game-iframe');
  const W = f && f.contentWindow, cc = W && W.cc;
  if (!cc) return { ok: false, reason: '游戏未就绪' };
  const ui = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell/PHomeScene/tray_display/module_HomeUI');
  if (!ui) return { ok: false, reason: '主场景 HomeUI 未就绪' };
  let hit = null;
  const find = (n) => {
    if (!n || hit) return;
    if (n.name === 'btn_album' && n.activeInHierarchy) { hit = n; return; }
    try { n.children.forEach(find); } catch (e) {}
  };
  find(ui);
  if (!hit) return { ok: false, reason: '找不到「鲜花」按钮 btn_album' };
  const ut = hit.getComponent(cc.UITransform);
  if (!ut) return { ok: false, reason: '「鲜花」按钮无 UITransform' };
  const box = ut.getBoundingBoxToWorld();
  const cx = box.x + box.width / 2, cy = box.y + box.height / 2;
  const vs = cc.view.getVisibleSize();
  const fx = vs.width ? cx / vs.width : 0;
  const fy = vs.height ? (vs.height - cy) / vs.height : 0;
  const ifr = f.getBoundingClientRect();
  const cvs = W.document.querySelector('canvas');
  const cr = cvs ? cvs.getBoundingClientRect() : null;
  const iw = W.innerWidth || (cr ? cr.width : ifr.width);
  const ih = W.innerHeight || (cr ? cr.height : ifr.height);
  const sx = iw ? ifr.width / iw : 1;
  const sy = ih ? ifr.height / ih : 1;
  return {
    ok: true,
    x: ifr.left + ((cr ? cr.left : 0) + fx * (cr ? cr.width : iw)) * sx,
    y: ifr.top + ((cr ? cr.top : 0) + fy * (cr ? cr.height : ih)) * sy,
  };
}
"""

CLOSE_POPUPS_JS = """
(names) => {
  const f = document.getElementById('game-iframe');
  const G = f && f.contentWindow && f.contentWindow.G;
  const tray = G && G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const closed = [];
  if (!tray || !tray.node) return closed;
  for (const c of tray.node.children) {
    if (!c.activeInHierarchy) continue;
    const key = c.name.replace(/^module_/, '');
    if (names.indexOf(key) < 0) continue;
    const comp = (c._components || []).find(x => x._proxy);
    const p = comp && comp._proxy;
    if (p && typeof p.close === 'function') {
      try { p.close(); closed.push(key); } catch (e) {}
    } else if (c.active) {
      c.active = false;
      closed.push(key);
    }
  }
  return closed;
}
"""

READ_STATS_JS = """
() => {
  const f = document.getElementById('game-iframe');
  const cc = f && f.contentWindow && f.contentWindow.cc;
  const G = f && f.contentWindow && f.contentWindow.G;
  if (!cc) return { ok: false, reason: '游戏未就绪' };
  const shell = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell');
  const scene = shell && shell.children.find(n => n.activeInHierarchy && n.name === 'PAlbumScene');
  if (!scene) return { ok: false, reason: '图鉴场景未打开' };
  let node = null;
  const walk = (n) => {
    if (!n || node) return;
    if (n.name === 'module_AlbumFlowerPanel') { node = n; return; }
    try { n.children.forEach(walk); } catch (e) {}
  };
  walk(scene);
  if (!node) return { ok: false, reason: '找不到鲜花图鉴面板' };
  const comp = (node._components || []).find(c => c._proxy);
  const p = comp && comp._proxy;
  if (!p || !Array.isArray(p._flowerList)) return { ok: false, reason: '图鉴数据未就绪' };

  const names = { 1: '凡品', 2: '普品', 3: '珍品', 4: '华品', 5: '仙品' };
  const counts = {};
  const owned = {};
  for (const k in names) {
    counts[names[k]] = { owned: 0, total: 0 };
    owned[names[k]] = [];
  }
  for (const it of p._flowerList) {
    if (!it || !it.iid) continue;
    const q = names[it.color];
    if (!q) continue;
    counts[q].total += 1;
    if (it.isLock === false) {
      counts[q].owned += 1;
      const lv = it.lv || 0;
      let growSec = 0, growTime = '', per = 0;
      try {
        // 游戏里的「收获间隔」：按花等级取 c_flowerLvl 合并后的 cd（秒）
        const cfg = G.UT.getFlowerLvlCfg(it.iid, lv);
        growSec = (cfg && cfg.cd) || 0;
        growTime = growSec ? G.TimeUT.getTimeDescBySec(growSec) : '';
        per = ((cfg && cfg.cropGets) || 0) * ((cfg && cfg.frequencys) || 0);
      } catch (e) {}
      owned[q].push({ iid: it.iid, name: it.name || '', lv, growSec, growTime, per });
    }
  }
  for (const q of Object.keys(owned)) owned[q].sort((a, b) => a.iid - b.iid);
  return { ok: true, counts, owned };
}
"""

# 与图鉴面板 initFlowerData() 等价：直接读配置表 c_flower + 培育数据 cultivateMgr.mbMap，
# 不需要打开图鉴、不需要回主场景，也不会打断正在运行的挂机。
READ_STATS_API_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W && W.G;
  const D = W && W.mo && W.mo.D;
  if (!G || !D) return { ok: false, reason: '游戏配置表未就绪' };
  const cm = G.gMgr && G.gMgr.cultivateMgr;
  if (!cm || !cm.mbMap) return { ok: false, reason: '培育数据未就绪' };
  const UT = G.UT || {};
  const names = { 1: '凡品', 2: '普品', 3: '珍品', 4: '华品', 5: '仙品' };
  const counts = {}, owned = {};
  for (const k in names) { counts[names[k]] = { owned: 0, total: 0 }; owned[names[k]] = []; }

  D.each('c_flower', (a) => {
    if (typeof UT.judgeItemForceShow === 'function' && !UT.judgeItemForceShow(a.isHide, a.id)) return;
    const s = D.get('c_item', a.id);
    const q = s && names[s.color];
    if (!q) return;
    counts[q].total += 1;
    const mb = cm.mbMap[a.id];
    const d = (mb && mb.d) || {};
    if (d.status !== 2) return;          // 图鉴 isLock === false 的口径
    counts[q].owned += 1;
    const lv = d.lvl || 0;
    let growSec = 0, growTime = '', per = 0;
    try {
      const cfg = UT.getFlowerLvlCfg(a.id, lv);
      growSec = (cfg && cfg.cd) || 0;
      growTime = growSec ? G.TimeUT.getTimeDescBySec(growSec) : '';
      per = ((cfg && cfg.cropGets) || 0) * ((cfg && cfg.frequencys) || 0);
    } catch (e) {}
    owned[q].push({ iid: a.id, name: s.name || '', lv, growSec, growTime, per });
  });
  for (const q of Object.keys(owned)) owned[q].sort((x, y) => x.iid - y.iid);
  return { ok: true, counts, owned, source: 'api' };
}
"""

STOCK_JS = """
(ids) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const u = W.G && W.G.usrCtrl;
  const out = {};
  if (!u) return out;
  for (const id of ids) {
    try { out[id] = u.getItemNum(id) || 0; } catch (e) { out[id] = 0; }
  }
  return out;
}
"""

CLOSE_ALBUM_JS = """() => {
  const f = document.getElementById('game-iframe');
  const cc = f && f.contentWindow && f.contentWindow.cc;
  if (!cc) return { ok: false, reason: '游戏未就绪' };
  const shell = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell');
  const scene = shell && shell.children.find(n => n.activeInHierarchy && n.name === 'PAlbumScene');
  if (!scene) return { ok: true, already: true };
  let node = null;
  const walk = (n) => {
    if (!n || node) return;
    if (n.name === 'module_AlbumFlowerPanel') { node = n; return; }
    try { n.children.forEach(walk); } catch (e) {}
  };
  walk(scene);
  const comp = node && (node._components || []).find(c => c._proxy);
  const p = comp && comp._proxy;
  if (p) {
    for (const k of ['_tap_btn_close', '_tap_btn_back', '_tap_btn_popScene']) {
      try {
        if (typeof p[k] === 'function') { p[k](); return { ok: true, called: k }; }
      } catch (e) {}
    }
  }
  try {
    f.contentWindow.G.uiMgr.pop();
    return { ok: true, called: 'uiMgr.pop' };
  } catch (e) {
    return { ok: false, reason: String(e) };
  }
}
"""


def per_plot_harvest(lv) -> int | None:
    """按花等级给「每块地本轮已收」：11~15=12，16=16，17~19=20，20+=25"""
    if not lv:
        return None
    for min_lv, amount in PER_PLOT_TIERS:
        if lv >= min_lv:
            return amount
    return None


def album_open(page) -> bool:
    try:
        return bool(page.evaluate(ALBUM_OPEN_JS).get("open"))
    except Exception:
        return False


def wait_home_ui(page, timeout: float = 60.0) -> bool:
    """等主场景和 HomeUI 都就绪；挂机在公会等场景时先等它回来"""
    end = time.time() + timeout
    while time.time() < end and not core.STOP:
        try:
            if page.evaluate(HOME_UI_STATE_JS).get("ui"):
                return True
        except Exception:
            pass
        page.wait_for_timeout(1000)
    return False


def _find_bot_pid():
    """找到真正的 game_auto.py Python 进程（隔着 caffeinate）。

    优先按 run.sh 的 pidfile 找它的子进程；pidfile 不存在时按进程名兜底，
    这样从别的目录/手动启动的挂机也能被暂停。
    """
    try:
        watchdog = int(BOT_PIDFILE.read_text().strip())
    except Exception:
        watchdog = 0
    try:
        out = subprocess.run(["ps", "-axo", "pid=,ppid=,command="],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        return None
    procs = {}
    for line in out.splitlines():
        parts = line.strip().split(None, 2)
        if len(parts) < 3:
            continue
        try:
            pid, ppid = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        procs[pid] = (ppid, parts[2])

    def is_bot(cmd: str) -> bool:
        return ("game_auto.py" in cmd and "python" in cmd.lower()
                and not cmd.strip().startswith("caffeinate"))

    if watchdog:
        stack, seen = [watchdog], set()
        while stack:
            cur = stack.pop()
            for pid, (ppid, cmd) in procs.items():
                if ppid == cur and pid not in seen:
                    seen.add(pid)
                    stack.append(pid)
        for pid in seen:
            if is_bot(procs[pid][1]):
                return pid
    # 兜底：pidfile 丢失/换了目录启动
    for pid, (ppid, cmd) in procs.items():
        if is_bot(cmd):
            return pid
    return None


def pause_bot(quiet: bool = False):
    """统计期间暂停挂机，避免它开弹窗/切场景打断图鉴；返回 PID 供恢复"""
    pid = _find_bot_pid()
    if not pid:
        return None
    try:
        os.kill(pid, signal.SIGSTOP)
    except OSError:
        return None
    if not quiet:
        core.log(f"鲜花统计：挂机正在运行，统计期间暂时暂停（PID {pid}），完成后自动恢复")
    return pid


def resume_bot(pid, quiet: bool = False) -> None:
    if not pid:
        return
    try:
        os.kill(pid, signal.SIGCONT)
        if not quiet:
            core.log(f"鲜花统计：挂机已恢复运行（PID {pid}）")
    except OSError as e:
        core.log(f"鲜花统计：恢复挂机失败（PID {pid}）：{e}")


def pause_when_home_ui(page, timeout: float = 90.0):
    """在主场景就绪的那一刻暂停挂机。

    挂机可能刚好在切场景（公会/竞赛），停在那里就永远等不到主界面，
    所以每次暂停后再确认一次；如果已切走就短暂恢复、等它回到主场景再停。
    """
    end = time.time() + timeout
    while time.time() < end and not core.STOP:
        try:
            if page.evaluate(HOME_UI_STATE_JS).get("ui"):
                pid = pause_bot(quiet=True)
                if not pid:
                    return None          # 挂机没在跑，无需暂停
                page.wait_for_timeout(500)
                try:
                    if page.evaluate(HOME_UI_STATE_JS).get("ui"):
                        core.log(f"鲜花统计：挂机正在运行，统计期间暂时暂停"
                                 f"（PID {pid}），完成后自动恢复")
                        return pid
                except Exception:
                    pass
                resume_bot(pid, quiet=True)   # 暂停时刚好切场景，恢复后重试
        except Exception:
            pass
        page.wait_for_timeout(800)
    return None


def _exit_on_signal(signum, frame):
    # 被 kill/关终端时也要走 finally，把暂停的挂机恢复回来
    raise SystemExit(1)


def click_flower_button(page) -> bool:
    pos = page.evaluate(BTN_POS_JS)
    if not pos.get("ok"):
        core.log(f"鲜花统计：{pos.get('reason')}")
        return False
    core.touch_tap(page, float(pos["x"]), float(pos["y"]))
    return True


def wait_album(page, timeout: float = 20.0) -> bool:
    end = time.time() + timeout
    while time.time() < end and not core.STOP:
        if album_open(page):
            return True
        page.wait_for_timeout(500)
    return album_open(page)


def wait_stats_data(page, timeout: float = 10.0) -> dict:
    """面板刚打开时数据可能还在同步，轮询到图鉴数据可读为止"""
    end = time.time() + timeout
    res = {}
    while time.time() < end and not core.STOP:
        res = page.evaluate(READ_STATS_JS) or {}
        if res.get("ok"):
            return res
        page.wait_for_timeout(500)
    return res


def plan_config() -> dict:
    """读取 config.json 的种植模式与补足阈值（库存模式才计算补充地块数）"""
    try:
        cfg = json.loads((Path(__file__).resolve().parent / "config.json").read_text("utf-8"))
        g = ((cfg.get("modules") or {}).get("garden") or {})
        return {"mode": g.get("mode") or "layout",
                "plant_under": int(g.get("plant_under") or 0)}
    except Exception:
        return {"mode": "layout", "plant_under": 0}


def fmt_cd(sec) -> str:
    """秒数转游戏风格「总分钟:秒」：333→05:33，2200→36:40，46800→780:00"""
    sec = int(sec or 0)
    if sec <= 0:
        return ""
    return f"{sec // 60:02d}:{sec % 60:02d}"


def build_report(stats: dict, stock: dict = None, plan: dict = None) -> dict:
    """给每朵花补上「每块地本轮已收」「现有库存」「补充地块数」"""
    owned = stats.get("owned") or {}
    stock = stock or {}
    plan = plan or {}
    mode = plan.get("mode") or "layout"
    target = int(plan.get("plant_under") or 0)
    for items in owned.values():
        for it in items:
            it["growSec"] = int(it.get("growSec") or 0)
            it["growTime"] = it.get("growTime") or fmt_cd(it["growSec"])
            # 等级分档没有覆盖到的低等级花，用游戏配置的「每块产量 = cropGets × frequencys」补上
            game_per = it.pop("per", None)
            per = per_plot_harvest(it.get("lv")) or game_per
            it["perPlotHarvest"] = per
            try:
                num = int(stock.get(str(it.get("iid"))) or 0)
            except (TypeError, ValueError):
                num = 0
            it["stock"] = num
            if mode == "stock" and target > 0 and per:
                need = max(0, target - num)
                it["addPlots"] = (need + per - 1) // per
            else:
                it["addPlots"] = 0
    return {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "perPlotHarvestRule": {
            "11-15": 12,
            "16": 16,
            "17-19": 20,
            "20+": 25,
        },
        "planMode": mode,
        "planStock": target,
        "counts": stats.get("counts") or {},
        "owned": owned,
    }


def save_report(data: dict) -> Path:
    tmp = STATS_FILE.with_name(STATS_FILE.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, STATS_FILE)
    return STATS_FILE


def collect_stats(page, args) -> dict:
    """在主场景点「鲜花」并读取图鉴数据；挂机切场景时会失败，交给外层重试"""
    if not wait_home_ui(page, max(20, args.timeout / 2)):
        return {"ok": False, "reason": "主场景 HomeUI 未就绪"}

    core.dedupe_home(page)

    if not album_open(page):
        # 先清掉会挡住底栏的临时弹窗，否则点「鲜花」会落在弹窗上
        closed = page.evaluate(CLOSE_POPUPS_JS, list(SAFE_POPUPS)) or []
        if closed:
            core.log(f"鲜花统计：已关闭挡路弹窗 {'、'.join(closed)}")
            page.wait_for_timeout(800)

        ok = album_open(page)
        tries = 0
        while not ok and tries < 3 and not core.STOP:
            tries += 1
            if not click_flower_button(page):
                return {"ok": False, "reason": "找不到「鲜花」按钮"}
            core.log(f"鲜花统计：已点击「鲜花」按钮（第 {tries} 次）")
            ok = wait_album(page, max(15, args.timeout / 2))
            if not ok:
                core.log(f"鲜花统计：第 {tries} 次点击「鲜花」后图鉴未打开，重试")
                page.wait_for_timeout(1000)
        if not ok:
            return {"ok": False, "reason": "图鉴打开超时（可能有弹窗遮挡）"}
        core.log("鲜花统计：图鉴已打开")

    return wait_stats_data(page, args.timeout)


def collect_stats_api(page) -> dict:
    """接口直读鲜花图鉴数据：不打开图鉴、不切场景、不暂停挂机"""
    try:
        res = page.evaluate(READ_STATS_API_JS) or {}
    except Exception as e:
        return {"ok": False, "reason": f"接口读取异常：{e!r}"}
    if not res.get("ok"):
        return {"ok": False, "reason": res.get("reason") or "接口数据未就绪"}
    counts = res.get("counts") or {}
    total = sum(int((c or {}).get("total") or 0) for c in counts.values())
    owned = sum(int((c or {}).get("owned") or 0) for c in counts.values())
    if not total or not owned:
        # 配置表/培育数据还没同步，避免把统计文件覆盖成空
        return {"ok": False, "reason": "鲜花配置或培育数据为空"}
    return res


def main() -> int:
    ap = argparse.ArgumentParser(description="统计鲜花图鉴已拥有的凡品/普品/珍品/华品/仙品，并附带每块地本轮已收")
    ap.add_argument("--timeout", type=float, default=60, help="等待图鉴打开/数据就绪的秒数，默认 60")
    ap.add_argument("--no-pause", action="store_true", help="统计期间不暂停正在运行的挂机")
    args = ap.parse_args()

    for sig in (signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(sig, _exit_on_signal)
        except (ValueError, OSError):
            pass

    sess = core.Session()
    bot_pid = None
    try:
        page = core.connect_with_retry(sess)

        # 优先接口直读：不打开图鉴、不切场景、不暂停挂机
        stats = collect_stats_api(page)
        if stats.get("ok"):
            core.log("鲜花统计：接口直读成功（未打开图鉴）")
        else:
            core.log(f"鲜花统计：接口直读不可用（{stats.get('reason') or '未知原因'}），回退图鉴流程")
            if not core.wait_home(page, 120):
                core.log("鲜花统计：没能进入花园主场景，请确认游戏已经登录")
                return 1

            if not args.no_pause:
                # 先等挂机回到主场景再暂停，避免把它停在公会/竞赛等场景里
                bot_pid = pause_when_home_ui(page, 120)
                if not bot_pid:
                    core.log("鲜花统计：没能在主场景暂停挂机，将直接在挂机运行中统计")
            if not wait_home_ui(page, 90):
                core.log("鲜花统计：主场景 HomeUI 未就绪，无法开始统计")
                return 1

            stats = {}
            for attempt in (1, 2):
                try:
                    stats = collect_stats(page, args)
                except Exception as e:
                    stats = {"ok": False, "reason": f"统计异常：{e!r}"}
                if stats.get("ok"):
                    break
                core.log(f"鲜花统计：第 {attempt} 次统计失败（{stats.get('reason') or '超时'}）")
                try:
                    page.evaluate(CLOSE_ALBUM_JS)
                except Exception:
                    pass
                if attempt == 1:
                    core.log("鲜花统计：等待主场景后重试一次")
                    if not core.wait_home(page, 120):
                        break

            if not stats.get("ok"):
                core.log(f"鲜花统计：统计失败（{stats.get('reason') or '未知原因'}），"
                         "请关闭挡路弹窗或先 ./run.sh stop 停掉挂机后重试")
                return 1

        ids = [it.get("iid") for items in (stats.get("owned") or {}).values()
               for it in (items or []) if it.get("iid")]
        stock = page.evaluate(STOCK_JS, ids) or {}
        plan = plan_config()
        path = save_report(build_report(stats, stock, plan))
        counts = stats.get("counts") or {}
        for q in QUALITY_ORDER:
            c = counts.get(q) or {"owned": 0, "total": 0}
            core.log(f"鲜花统计：{q} 已拥有 {c['owned']} / 共 {c['total']}")
        if plan.get("mode") == "stock" and plan.get("plant_under"):
            core.log(f"鲜花统计：已按库存阈值 {plan['plant_under']} 计算现有库存与补充地块数")
        core.log(f"鲜花统计：已写入 {path}")
        return 0
    finally:
        try:
            if 'page' in locals() and page and not page.is_closed():
                page.evaluate(CLOSE_ALBUM_JS)
                page.wait_for_timeout(600)
        except Exception:
            pass
        resume_bot(bot_pid)
        sess.reset()


if __name__ == "__main__":
    raise SystemExit(main())
