#!/usr/bin/env python3
"""《行蚁搬画》自动游玩 —— 由 Web 控制台「游戏」页签调用

    .venv/bin/python webui/ant_moving.py start
    .venv/bin/python webui/ant_moving.py stop
    .venv/bin/python webui/ant_moving.py status

玩法（从游戏内 AntMovingGameLogic / Peel 的实现整理）：
    1. 上方是待搬的像素画（46×40 格，每格一种颜色），整幅画必须被蚂蚁全部搬空才算过关；
    2. 下方货架分若干条队列（lane），每条队列按顺序排着「画块箱」，
       只有队首（index 0）的箱子能点；点一下箱子就上架到空槽位（slot），
       蚂蚁开始把画上同色格子搬进箱子，箱子 remaining 归零后收工、腾出槽位；
    3. 画只能「从外向内」剥：颜色必须已经暴露在空气里（外侧空腔可达）才有蚂蚁搬得动，
       当前不可达的箱子上架后搬不动，会一直占着槽位，槽位占满且都搬不动就判负；
    4. 绑定箱（blockBind）两两同层，必须同时上架、一次占两个槽位；
    5. 剩余空间（slot）默认 5 个，另有 2 个需复活/道具解锁。

自动策略：
    - 只上架「当前颜色可达」的队首箱：直接调用游戏自己的 Peel 规划试算（L.makePlan），
      与游戏内部 spawnAnts 的判据完全一致，不会把搬不动的箱子上架占坑；
    - 优先上架能一次搬完、剩余量小的箱子，尽快腾出槽位；
    - 有空槽但队首全都不可达时，用「随机打乱」道具（1659）重排队列；
    - 判负直接结算退出，判胜自动点结算并开下一局。

实现说明：对局逻辑挂在 module_ActAntMovingGame 的 currentView._gameLogic 上，
点击走游戏自己的 L.click(boxId) + view.netPlayGame()，与手点箱子完全同一条链路
（包括消除判定、进度同步），不做任何屏幕坐标点击。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "ant_moving_state.json"
STOP_FILE = ROOT / "ant_moving.stop"
CDP = "http://127.0.0.1:9222"

# 公共 JS：取游戏窗口 / 找 UI 节点 / 拿代理对象
_HELP = r"""
  const f = (window.__gkIframe && window.__gkIframe()) || document.getElementById('game-iframe');
  if (!f) return { ok: false, reason: 'no-iframe' };
  const W = f.contentWindow;
  const cc = W && W.cc, G = W && W.G;
  if (!cc || !G) return { ok: false, reason: 'game-booting' };
  const walk = (n, d, nm, box) => {
    if (!n || d > 70 || box.hit) return;
    if (n.name === nm) { box.hit = n; return; }
    (n.children || []).forEach(x => walk(x, d + 1, nm, box));
  };
  const findUI = (nm) => {
    const box = { hit: null };
    if (G.uiMgr && G.uiMgr.uiStage) walk(G.uiMgr.uiStage, 0, nm, box);
    return box.hit;
  };
  const live = (nm) => {
    const n = findUI(nm);
    return n && n.activeInHierarchy ? n : null;
  };
  const countActive = (nm) => {
    let c = 0;
    const w = (n, d) => {
      if (!n || d > 70) return;
      if (n.name === nm && n.activeInHierarchy) c++;
      (n.children || []).forEach(x => w(x, d + 1));
    };
    if (G.uiMgr && G.uiMgr.uiStage) w(G.uiMgr.uiStage, 0);
    return c;
  };
  const activeNodes = (nm) => {
    const out = [];
    const w = (n, d) => {
      if (!n || d > 70) return;
      if (n.name === nm && n.activeInHierarchy) out.push(n);
      (n.children || []).forEach(x => w(x, d + 1));
    };
    if (G.uiMgr && G.uiMgr.uiStage) w(G.uiMgr.uiStage, 0);
    return out;
  };
  const proxyOf = (n) => {
    if (!n) return null;
    const c = (n._components || []).find(x => x._proxy);
    return c ? c._proxy : null;
  };
"""

STATE_JS = "() => {" + _HELP + r"""
  const out = { ok: true };
  out.scene = cc.director.getScene() ? cc.director.getScene().name : null;
  const gameNode = live('module_ActAntMovingGame');
  out.panel = !!live('module_ActAntMovingPanel');
  out.game = !!gameNode;
  out.gameCount = countActive('module_ActAntMovingGame');
  out.result = !!live('module_ActAntMovingResultDlg');
  out.resultCount = countActive('module_ActAntMovingResultDlg');
  out.rescue = !!live('module_ActAntMovingRescueDlg');
  out.help = !!live('module_ActAntMovingHelpDlg');
  try {
    const cm = G.uiMgr.curModule;
    out.uiScene = cm ? (cm.__classPath || cm.name || 'scene') : null;
  } catch (e) { out.uiScene = null; }
  try {
    const act = G.actMgr.getActByTmpType(5604);
    const cfg = G.D.m_c_actAntMoving();
    out.vit = act ? act.getBagItem(cfg.$item) : null;
    out.upsetN = act ? act.getBagItem(cfg.$item3) : null;
    const ad = (act && act.d && act.d.ext && act.d.ext.antMovingData) || {};
    out.totalScore = ad.totalScore || 0;
    let nm = Number(ad.lastRate);
    if (!(nm >= 0 && nm <= 3)) nm = 0;
    out.nextRate = cfg.$rate[nm] || 0;      // 下一局每个箱子上架消耗的体力
  } catch (e) { out.actErr = String(e); }
  if (!gameNode) return out;
  const P = proxyOf(gameNode);
  const v = P && P.currentView, L = v && v._gameLogic;
  out.logic = !!L;
  if (!L) return out;
  out.mode = P._mode;
  out.status = L.status;
  out.items = L.items.length;
  out.picked = L.picked;
  out.total = L.total;
  out.ants = L.ants.length;
  out.empty = L.emptySlots();
  out.slotUsed = L.slots.filter(x => x !== null).length;
  out.score = Math.floor(v._score || 0);
  try { out.rate = G.D.m_c_actAntMoving().$rate[P._mode] || 0; } catch (e) { out.rate = 0; }
  try { out.upsetable = v.upsetable(); } catch (e) { out.upsetable = false; }
  return out;
}"""

PLAN_JS = "() => {" + _HELP + r"""
  const P = proxyOf(live('module_ActAntMovingGame'));
  const v = P && P.currentView, L = v && v._gameLogic;
  if (!L) return { ok: false, reason: 'no-logic' };
  const out = { ok: true, empty: L.emptySlots(), cands: [] };
  for (const b of L.boxs) {
    if (b.state !== 0 || b.index !== 0) continue;
    let plan = [];
    try { plan = L.makePlan(b, Math.max(1, Math.min(b.remaining, 60))) || []; } catch (e) { plan = []; }
    const pt = L.partnerOf(b);
    out.cands.push({
      id: b.id, lane: b.lane, color: b.color, remaining: b.remaining, plan: plan.length,
      partner: pt ? { id: pt.id, idx: pt.index, st: pt.state, lane: pt.lane } : null,
    });
  }
  return out;
}"""

CLICK_JS = "(boxId) => {" + _HELP + r"""
  const P = proxyOf(live('module_ActAntMovingGame'));
  const v = P && P.currentView, L = v && v._gameLogic;
  if (!L) return { ok: false, reason: 'no-logic' };
  const code = L.click(boxId);
  if (code === 0) {
    try { v.netPlayGame(); } catch (e) { return { ok: true, code, syncErr: String(e) }; }
  }
  return { ok: true, code };
}"""

OPEN_PANEL_JS = "() => {" + _HELP + r"""
  if (live('module_ActAntMovingPanel')) return { ok: true, already: true };
  // 注意：show() 只接受 prefab 相对路径（内部会补 wgts/ 前缀和 .prefab 后缀），
  // 只传模块名会报 "can not find prefab"，面板静默不出现。
  const cm = G.uiMgr.curModule;
  if (!cm) return { ok: false, reason: 'no-scene' };
  window.__antPanelErr = null;
  try {
    G.uiMgr.show('act/antMoving/ActAntMovingPanel', {
      cb: function (e) { window.__antPanelErr = e ? String(e) : ''; },
    });
  } catch (e) { return { ok: false, reason: String(e) }; }
  return { ok: true, scene: cm.__classPath || cm.name || '' };
}"""

BEGIN_JS = "() => {" + _HELP + r"""
  const P = proxyOf(live('module_ActAntMovingPanel'));
  if (!P || typeof P._tap_btn_begin !== 'function') return { ok: false, reason: 'panel-not-ready' };
  try { P._tap_btn_begin(); return { ok: true }; } catch (e) { return { ok: false, reason: String(e) }; }
}"""

# 兜底开局：面板按钮依赖 ctrl.enter 完成，刚打开面板时可能没反应。
# 注意：这里必须防止重复压入对局界面（每 show 一次就多一个对局实例，
# 两个实例会各自结算、各弹一个结果框），所以 push 前再确认一次节点是否存在。
START_DIRECT_JS = "() => {" + _HELP + r"""
  if (findUI('module_ActAntMovingGame')) return { ok: true, exists: true };
  const act = G.actMgr.getActByTmpType(5604);
  if (!act) return { ok: false, reason: 'no-act' };
  const ad = (act.d.ext && act.d.ext.antMovingData) || {};
  const md = ad.mapData || {};
  let mode = Number(ad.lastRate);
  if (!(mode >= 0 && mode <= 3) || !md[mode]) mode = 0;
  const open = () => {
    if (!findUI('module_ActAntMovingGame')) {
      try { G.uiMgr.show('act/antMoving/ActAntMovingGame'); } catch (e) {}
    }
  };
  const st = md[mode] ? md[mode].gameStatus : 0;
  if (st === 1) { open(); return { ok: true, mode, reused: true }; }
  try {
    G.gMgr.actAntMovingCtrl.gameStart(act.d.batchId, mode, open, function () {});
    return { ok: true, mode, started: true };
  } catch (e) { return { ok: false, reason: String(e) }; }
}"""

# 随机打乱：只有队首颜色全都不可达时才用，消耗道具 1659
UPSET_JS = "() => {" + _HELP + r"""
  const P = proxyOf(live('module_ActAntMovingGame'));
  const v = P && P.currentView;
  if (!v) return { ok: false, reason: 'no-view' };
  let ok = false;
  try { ok = v.upsetable(); } catch (e) { return { ok: false, reason: String(e) }; }
  if (!ok) return { ok: false, reason: 'upset-unavailable' };
  try { v.doUpset(); return { ok: true }; } catch (e) { return { ok: false, reason: String(e) }; }
}"""

# 判负：复活弹窗里直接选「结算」
SETTLE_JS = "() => {" + _HELP + r"""
  const dp = proxyOf(live('module_ActAntMovingRescueDlg'));
  if (dp && typeof dp._tap_btn_end === 'function') {
    try { dp._tap_btn_end(); return { ok: true, via: 'rescue' }; } catch (e) { return { ok: false, reason: String(e) }; }
  }
  const P = proxyOf(live('module_ActAntMovingGame'));
  if (P && typeof P._settleGame === 'function') {
    try { P._settleGame(); return { ok: true, via: 'settle' }; } catch (e) { return { ok: false, reason: String(e) }; }
  }
  return { ok: false, reason: 'no-target' };
}"""

CLOSE_RESULT_JS = "() => {" + _HELP + r"""
  const P = proxyOf(live('module_ActAntMovingResultDlg'));
  if (!P) return { ok: false, reason: 'no-dlg' };
  for (const fn of ['_tap_btn_close', '_tap_btn_ok', '_tap_btn_confirm', 'close']) {
    if (typeof P[fn] === 'function') {
      try { P[fn](); return { ok: true, via: fn }; } catch (e) {}
    }
  }
  return { ok: false, reason: 'no-close' };
}"""

CLOSE_HELP_JS = "() => {" + _HELP + r"""
  const P = proxyOf(live('module_ActAntMovingHelpDlg'));
  if (!P) return { ok: false, reason: 'no-dlg' };
  for (const fn of ['_tap_btn_close', '_tap_btn_ok', 'close']) {
    if (typeof P[fn] === 'function') {
      try { P[fn](); return { ok: true, via: fn }; } catch (e) {}
    }
  }
  return { ok: false, reason: 'no-close' };
}"""

CLOSE_GAME_JS = "() => {" + _HELP + r"""
  // 结果框可能因历史重复实例弹了多个，逐个关；对局界面同理，直到没有激活节点
  const closeAll = (moduleName, nodeName) => {
    for (let i = 0; i < 8; i++) {
      if (!countActive(nodeName)) break;
      try { G.uiMgr.close(moduleName); } catch (e) {}
    }
    return countActive(nodeName);
  };
  const res = {
    result: closeAll('ActAntMovingResultDlg', 'module_ActAntMovingResultDlg'),
    rescue: closeAll('ActAntMovingRescueDlg', 'module_ActAntMovingRescueDlg'),
    game: closeAll('ActAntMovingGame', 'module_ActAntMovingGame'),
    panel: closeAll('ActAntMovingPanel', 'module_ActAntMovingPanel'),
  };
  // 关键：活动玩法跑在独立的 PActScene（黑底场景）里，只关模块不会退出这个场景，
  // 模块全关后就只剩一块黑底 → 整屏漆黑。这里把非主界面的场景逐个弹出。
  let popped = 0;
  for (let i = 0; i < 3; i++) {
    const cm = G.uiMgr.curModule;
    const nm = cm ? (cm.__classPath || cm.name || '') : '';
    if (!nm || nm.indexOf('PHomeScene') >= 0) break;
    try { G.uiMgr.pop(); } catch (e) { break; }
    popped++;
  }
  return { ok: true, res, popped };
}"""

# 去重：历史上重复 show 会产生多个对局实例，各自结算会多弹一个结果框。
# 保留进度最多（picked 最大）的那个，其余直接销毁。
DEDUP_JS = "() => {" + _HELP + r"""
  const list = activeNodes('module_ActAntMovingGame');
  if (list.length < 2) return { ok: true, kept: list.length, destroyed: 0 };
  const scored = list.map(n => {
    const P = proxyOf(n);
    const v = P && P.currentView, L = v && v._gameLogic;
    return { n, picked: L ? L.picked : -1 };
  });
  scored.sort((a, b) => b.picked - a.picked);
  let destroyed = 0;
  for (let i = 1; i < scored.length; i++) {
    try { scored[i].n.destroy(); destroyed++; } catch (e) {}
  }
  return { ok: true, kept: list.length - destroyed, destroyed };
}"""


# --------------------------------------------------------------------------
# 状态文件
# --------------------------------------------------------------------------

def _read_state() -> dict:
    try:
        d = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _write_state(**kw) -> None:
    d = _read_state()
    d.update(kw)
    d["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def status() -> dict:
    d = _read_state()
    pid = int(d.get("pid") or 0)
    running = bool(d.get("running")) and pid and _pid_alive(pid)
    d["running"] = bool(running)
    d["ok"] = True
    return d


def start(games: int = 1) -> dict:
    st = status()
    if st.get("running"):
        return {"ok": True, "msg": "已经在运行", **st}
    STOP_FILE.unlink(missing_ok=True)
    py = str(ROOT.parent / ".venv" / "bin" / "python")
    if not Path(py).exists():
        py = sys.executable
    p = subprocess.Popen(
        [py, str(Path(__file__)), "run", "--games", str(max(1, int(games)))],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    _write_state(running=True, pid=p.pid, phase="启动中", note="",
                 games_plan=max(1, int(games)), games_done=0, moves=0, score=0, items=0)
    return {"ok": True, "msg": "已开始", **status()}


def stop() -> dict:
    """让正在跑的脚本自己收尾（收对局界面）后退出；超时再强杀。
    注意：这里不要直连 CDP 去点关闭——外部再开一个 CDP 连接容易把游戏页一起关掉。"""
    STOP_FILE.write_text("1", encoding="utf-8")
    d = _read_state()
    pid = int(d.get("pid") or 0)
    for _ in range(24):
        if not pid or not _pid_alive(pid):
            break
        time.sleep(0.25)
    if pid and _pid_alive(pid):
        try:
            os.kill(pid, 15)
        except Exception:
            pass
    _write_state(running=False, phase="已停止", pid=0)
    return {"ok": True, "msg": "已停止", **status()}


# --------------------------------------------------------------------------
# 决策
# --------------------------------------------------------------------------

def _choose(cands: list, empty: int):
    """从「当前颜色可达」的队首箱里挑一个最划算的上架"""
    best, best_sc = None, None
    for b in cands:
        plan = int(b.get("plan") or 0)
        if plan <= 0:
            continue
        pt = b.get("partner")
        if pt:
            # 绑定箱必须同层（都在队首）且都还没上架，并且一次要占两个槽位
            if pt.get("st") != 0 or pt.get("idx") != 0:
                continue
            if empty < 2:
                continue
        elif empty < 1:
            continue
        rem = int(b.get("remaining") or 0)
        # 能一次搬完的优先（马上腾槽位），其次可搬数量多、剩余量小
        sc = plan * 10 - rem + (500 if plan >= rem else 0)
        if best_sc is None or sc > best_sc:
            best, best_sc = b, sc
    return best


# --------------------------------------------------------------------------
# 自动游玩主循环
# --------------------------------------------------------------------------

def _pick_page(browser):
    """选一个已加载游戏窗口的页面"""
    fallback = None
    for ctx in browser.contexts:
        for pg in ctx.pages:
            if "xjskp" not in (pg.url or ""):
                continue
            try:
                info = pg.evaluate(
                    "() => { const f = (window.__gkIframe && window.__gkIframe())"
                    " || document.getElementById('game-iframe');"
                    " const W = f && f.contentWindow;"
                    " return { has: !!f, ready: !!(W && W.cc && W.G) }; }"
                )
            except Exception:
                continue
            if not info.get("has"):
                continue
            if info.get("ready"):
                return pg
            fallback = fallback or pg
    return fallback


def run(games: int = 1) -> None:
    from playwright.sync_api import sync_playwright

    STOP_FILE.unlink(missing_ok=True)
    _write_state(running=True, pid=os.getpid(), phase="连接游戏",
                 games_plan=games, games_done=0, moves=0, score=0, items=0, note="")

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP, timeout=20000)
        done = 0
        moves = 0
        start_tries = 0
        wait_rounds = 0
        counted = False          # 当前这局的结算是否已计数
        last_pick = -1
        stall_since = time.time()
        win_since = 0.0
        next_start_at = 0.0

        def ev(page, js, arg=None):
            try:
                return page.evaluate(js, arg)
            except Exception as e:
                return {"ok": False, "error": str(e)[:200]}

        try:
            while not STOP_FILE.exists():
                page = _pick_page(browser)
                if page is None:
                    _write_state(phase="等待游戏页面", note="找不到游戏页面")
                    time.sleep(1.5)
                    continue

                st = ev(page, STATE_JS)
                if not st.get("ok"):
                    _write_state(phase="等待游戏就绪", note=st.get("reason") or st.get("error") or "")
                    time.sleep(1.5)
                    continue

                _write_state(phase="运行中", games_done=done, moves=moves,
                             score=st.get("score") or 0, items=st.get("items") or 0,
                             vit=st.get("vit"), mode=st.get("mode"), note="")

                # 历史上重复 show 会留下多个对局实例，先收敛到一个再继续
                if st.get("gameCount", 0) > 1:
                    ev(page, DEDUP_JS)
                    time.sleep(0.6)
                    st = ev(page, STATE_JS) or st

                # 1) 结算弹窗：关闭。判胜时游戏自己会在关闭后直接开下一局
                if st.get("result"):
                    ev(page, CLOSE_RESULT_JS)
                    if not counted:
                        counted = True
                        done += 1
                        _write_state(games_done=done)
                    time.sleep(1.6)
                    if done >= games:
                        ev(page, CLOSE_GAME_JS)
                        # 结算时游戏会自动重开一局（异步），晚一步可能又把对局界面/活动场景压回来，
                        # 再收一遍并确认回到主界面，避免留下黑底活动场景
                        time.sleep(2.0)
                        ev(page, CLOSE_GAME_JS)
                        _write_state(phase="已完成", note="")
                        break
                    continue

                # 2) 复活弹窗：直接结算，不进广告/不复活
                if st.get("rescue"):
                    ev(page, SETTLE_JS)
                    time.sleep(2.0)
                    continue

                # 3) 玩法说明等遮挡弹窗
                if st.get("help"):
                    ev(page, CLOSE_HELP_JS)
                    time.sleep(0.6)
                    continue

                # 4) 不在对局：开局
                if not st.get("game") or not st.get("logic"):
                    if done >= games:
                        break
                    nrate = int(st.get("nextRate") or 0)
                    if nrate and st.get("vit") is not None and int(st.get("vit")) < nrate:
                        _write_state(phase="已停止", note="体力不足，停止自动游玩")
                        break
                    if time.time() < next_start_at:
                        time.sleep(0.6)
                        continue
                    # 只有主界面（PHomeScene）才能压入活动面板；
                    # 若上次异常退出把 PActScene 留在栈里（屏幕全黑），这里主动弹回主界面
                    ui_scene = str(st.get("uiScene") or "")
                    if "PHomeScene" not in ui_scene:
                        if "ActScene" in ui_scene and not st.get("game") and not st.get("panel"):
                            ev(page, CLOSE_GAME_JS)
                            _write_state(note="已清理残留的活动场景，返回游戏主界面")
                            next_start_at = time.time() + 2.0
                        else:
                            _write_state(note="当前不在游戏主界面，等待返回（%s）" % (ui_scene or "场景加载中"))
                            next_start_at = time.time() + 5.0
                        continue
                    # 先确保活动面板打开（prefab 异步加载，需要轮询等它出现）
                    if not st.get("panel"):
                        ev(page, OPEN_PANEL_JS)
                        for _ in range(8):
                            time.sleep(0.6)
                            st = ev(page, STATE_JS)
                            if st.get("panel") or st.get("game"):
                                break
                    if not st.get("panel"):
                        # 面板一直不出现：多半是活动资源包还在下载（刚重载过页面时常见），继续等
                        wait_rounds += 1
                        _write_state(note="活动面板资源加载中，等待…")
                        next_start_at = time.time() + 3.0
                        if wait_rounds >= 60:
                            _write_state(phase="已停止", note="活动面板长时间未就绪，停止自动游玩")
                            break
                        continue
                    wait_rounds = 0
                    ev(page, BEGIN_JS)
                    time.sleep(2.2)
                    st2 = ev(page, STATE_JS)
                    if not st2.get("game"):
                        ev(page, START_DIRECT_JS)
                        time.sleep(3.0)
                        st2 = ev(page, STATE_JS)
                    if not st2.get("game"):
                        # 对局界面 prefab 加载慢时再等一会，不要立刻重复压入
                        for _ in range(4):
                            time.sleep(0.8)
                            st2 = ev(page, STATE_JS)
                            if st2.get("game"):
                                break
                    if not st2.get("game"):
                        start_tries += 1
                        _write_state(note="开局未成功，重试中")
                        next_start_at = time.time() + 3.0
                        if start_tries >= 6:
                            _write_state(phase="已停止", note="开局失败：活动面板/接口无响应")
                            break
                        continue
                    start_tries = 0
                    wait_rounds = 0
                    counted = False
                    last_pick = -1
                    stall_since = time.time()
                    _write_state(phase="对局中", note="")
                    time.sleep(1.6)
                    continue

                # 5) 判负：立即结算（别等 550ms 的失败缓冲反复重试）
                if st.get("status") == 2:
                    ev(page, SETTLE_JS)
                    time.sleep(2.0)
                    continue

                # 6) 判胜：等游戏自己发 gameOver 并弹结算
                if st.get("status") == 1:
                    if not win_since:
                        win_since = time.time()
                    elif time.time() - win_since > 20 and not st.get("result"):
                        # 结算弹窗迟迟不出现：直接收起对局界面，避免卡死
                        ev(page, CLOSE_GAME_JS)
                        win_since = 0.0
                        _write_state(note="判胜后未弹出结算，已收起对局界面")
                    time.sleep(0.8)
                    continue
                win_since = 0.0

                # 体力不够再上架箱子：直接停，避免绕过客户端校验发无效请求
                vit, rate = st.get("vit"), int(st.get("rate") or 0)
                if rate and vit is not None and int(vit) < rate:
                    ev(page, CLOSE_GAME_JS)
                    _write_state(phase="已停止", note="体力不足，停止自动游玩")
                    break

                # 7) 正常对局：补箱子上架
                picked = int(st.get("picked") or 0)
                if picked != last_pick:
                    last_pick = picked
                    stall_since = time.time()

                acted = 0
                for _ in range(3):        # 每轮最多补 3 个，避免一瞬间连点
                    pl = ev(page, PLAN_JS)
                    if not pl.get("ok"):
                        break
                    pick = _choose(pl.get("cands") or [], len(pl.get("empty") or []))
                    if not pick:
                        break
                    r = ev(page, CLICK_JS, pick["id"])
                    if r.get("code") != 0:
                        break
                    acted += 1
                    moves += 1
                    time.sleep(0.35)
                if acted:
                    _write_state(moves=moves)
                    continue

                # 没有可上架的箱子：队列队首颜色都没暴露 → 用打乱道具重排
                idle = time.time() - stall_since
                can_upset = bool(st.get("upsetable")) and int(st.get("upsetN") or 0) > 0
                if st.get("empty") and can_upset and (idle >= 6 or st.get("ants") == 0):
                    ur = ev(page, UPSET_JS)
                    if ur.get("ok"):
                        stall_since = time.time()
                        _write_state(note="队首颜色不可达，已使用随机打乱")
                        time.sleep(2.6)
                        continue
                if idle >= 90 and not st.get("ants"):
                    # 长时间完全没进展：先结算退出，避免占着槽位空转
                    ev(page, SETTLE_JS)
                    _write_state(note="长时间无进展，结算退出")
                    time.sleep(2.0)
                    continue
                time.sleep(0.5)

            # 用户点了停止：先把对局界面收掉再退出，别把全屏面板留在游戏主界面上
            try:
                page = _pick_page(browser)
                if page is not None:
                    page.evaluate(CLOSE_GAME_JS)
                    time.sleep(1.5)
                    page.evaluate(CLOSE_GAME_JS)
            except Exception:
                pass
        finally:
            _write_state(running=False, pid=0, phase="已停止")


def main() -> int:
    args = sys.argv[1:]
    cmd = args[0] if args else "status"
    games = 1
    if "--games" in args:
        try:
            games = max(1, int(args[args.index("--games") + 1]))
        except (IndexError, ValueError):
            games = 1
    if cmd == "start":
        print(json.dumps(start(games), ensure_ascii=False))
        return 0
    if cmd == "stop":
        print(json.dumps(stop(), ensure_ascii=False))
        return 0
    if cmd == "status":
        print(json.dumps(status(), ensure_ascii=False))
        return 0
    if cmd == "run":
        run(games)
        return 0
    print(__doc__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
