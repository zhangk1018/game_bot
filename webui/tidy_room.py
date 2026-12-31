#!/usr/bin/env python3
"""《巧理花庭》自动游玩 —— 由 Web 控制台「游戏」页签调用

    .venv/bin/python webui/tidy_room.py start [--games N]
    .venv/bin/python webui/tidy_room.py stop
    .venv/bin/python webui/tidy_room.py status

玩法（游戏内「活动 → 巧理花庭」，tmpType 5605，layer act/tidyRoom/ActTidyRoomPanel）：
    1. 桌面是层层堆叠的杂物，只有没被别的杂物盖住的那件才能点；
    2. 点中的杂物会飞进「分类收纳箱」：同类型进同一个箱子，箱子按配表顺序
       逐个解锁，攒够 need 件就装满、换成下一种类型，全部装完即清图；
    3. 当前没有对应收纳箱的杂物会先放进下方的「暂存槽位」（开局 5 个、
       复活后临时 +2）。槽位全满且没有可点的同类杂物就判负，弹出复活框；
    4. 杂物下面压着宝箱（1668），把上面的杂物整理掉就能收走宝箱；
    5. 每整理一件消耗 1 份活动体力（1663）× 倍率，本局分数结算进活动总分；
    6. 清图后自动开下一张图，直到体力不足或控制台点停止。

自动策略（不点屏幕坐标，全部走游戏自己的点击链路）：
    - 只调用 currentView._pickItemById(id)，与手点完全同一条链路
      （含 server 校验 gameSync opType=1、飞行动画、槽位/收纳箱推进）；
    - 决策顺序：① 当前收纳箱同类型且可直接入箱 → 先点（不占槽位）；
      ② 宝箱 → 点掉（不占槽位、有奖励）；③ 用一局内的浅层预判挑「点掉后
      能露出可入箱杂物」的那件；④ 都没有就把下一种收纳箱的类型先垫进槽位；
    - 槽位永远保留至少 1 个空位：一旦填满会立刻判负，所以宁可不点；
    - 判负复活优先用元宝（10/次，控制台显示余额），没有元宝再看免费复活，
      都没有就结算退出；
    - 体力不足（体力 < 倍率消耗）或控制台停止时，先结算当前图再退出。

实现说明：与《行蚁搬画》同款，脚本独立进程运行（不复用挂机循环），
所以开始前请先停掉挂机进程（run.sh stop），玩完再启动，避免两边同时操作游戏页。
"""
from __future__ import annotations

import json
import os
import random
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "tidy_room_state.json"
STOP_FILE = ROOT / "tidy_room.stop"
LOG_FILE = ROOT.parent / "logs" / "tidy_room.log"
CDP = "http://127.0.0.1:9222"

ACT_TYPE = 5605          # 巧理花庭活动类型
VIT_ID = 1663            # 活动体力
BOX_ID = 1668            # 宝箱
SLOT_KEEP_FREE = 1       # 槽位至少留几个空位（填满即判负）
PICK_PACE = (0.55, 1.05)  # 两次点击之间的间隔，模拟手点
MAX_REVIVE_PER_MAP = 20  # 单张图最多复活次数，避免元宝被刷光

_HELP = r"""
  const f = (window.__gkIframe && window.__gkIframe()) || document.getElementById('game-iframe');
  if (!f) return { ok: false, reason: 'no-iframe' };
  const W = f.contentWindow;
  const cc = W && W.cc, G = W && W.G;
  if (!cc || !G) return { ok: false, reason: 'game-booting' };
  const find = (nm) => {
    let hit = null;
    const walk = (n, d) => {
      if (!n || d > 70 || hit) return;
      if (n.name === nm) { hit = n; return; }
      (n.children || []).forEach(k => walk(k, d + 1));
    };
    walk(cc.director.getScene(), 0);
    return hit;
  };
  const live = (nm) => { const n = find(nm); return n && n.activeInHierarchy ? n : null; };
  const proxyOf = (n) => { const c = n && (n._components || []).find(x => x._proxy); return c ? c._proxy : null; };
"""

STATE_JS = "() => {" + _HELP + r"""
  const out = { ok: true };
  out.result = !!live('module_ActTidyRoomResultDlg');
  out.rescue = !!live('module_ActTidyRoomRescueDlg');
  out.help = !!live('module_ActTidyRoomHelpDlg');
  out.panel = !!live('module_ActTidyRoomPanel');
  try { out.uiScene = G.uiMgr.curModule ? (G.uiMgr.curModule.__classPath || G.uiMgr.curModule.name || '') : ''; } catch (e) { out.uiScene = ''; }
  const node = live('module_ActTidyRoomGame');
  out.game = !!node;
  if (!node) return out;
  const P = proxyOf(node);
  const v = P && P.currentView;
  if (!v) { out.noView = true; return out; }
  const U = G.GameTidyRoomUT, AU = G.ActTidyRoomUT;
  const md = AU.getModeMapData(v._mode, v._actCtrl) || {};
  out.mode = v._mode;
  out.mapId = v._mapId;
  out.cap = U.getSlotCap(md);
  out.slots = (v._logic.slots || []).length;
  out.baskets = v._logic.baskets.map(b => [b.type, b.got, b.need]);
  out.collectIdx = v._logic.collectIdx;
  out.cfg = v._collectCfg;
  out.remain = v._scene.length;
  out.busy = !!(v._busy || v._pickSyncing || v._filling || v._queueSettling);
  out.score = (P.d && P.d._score) || 0;
  out.tot = (P.d && P.d._totScore) || 0;
  const boxCfg = v._boxCfgOf(v._mapId);
  const cands = [];
  for (const id of v._scene) {
    const nd = v._nodeMap[id];
    if (!nd || !U.canPick(v._scene, v._rule, id)) continue;
    cands.push([id, nd.type, U.isBoxMapItem(boxCfg, id) ? 1 : 0]);
  }
  out.cands = cands;
  try {
    const act = G.actMgr.getActByTmpType(ACT_TYPE);
    out.vit = act && act.getBagItem ? Number(act.getBagItem(VIT_ID)) || 0 : null;
    out.box = act && act.getBagItem ? Number(act.getBagItem(BOX_ID)) || 0 : null;
  } catch (e) {}
  try {
    const cfg = G.D.m_c_actTidyRoom();
    out.cost = Number((cfg.$rate || [])[v._mode] || 1);
  } catch (e) { out.cost = 1; }
  return out;
}
""".replace("ACT_TYPE", str(ACT_TYPE)).replace("VIT_ID", str(VIT_ID)).replace("BOX_ID", str(BOX_ID))

# 浅层预判：点掉某件后能露出什么（可入箱的同类件 / 宝箱）
EXPOSE_JS = "() => {" + _HELP + r"""
  const node = live('module_ActTidyRoomGame');
  const P = proxyOf(node);
  const v = P && P.currentView;
  if (!v) return { ok: false };
  const U = G.GameTidyRoomUT;
  const boxCfg = v._boxCfgOf(v._mapId);
  const cur = {};
  v._logic.baskets.forEach(b => { cur[b.type] = 1; });
  const out = [];
  for (const id of v._scene) {
    if (!U.canPick(v._scene, v._rule, id)) continue;
    const nd = v._nodeMap[id];
    if (!nd || U.isBoxMapItem(boxCfg, id)) continue;
    const scene2 = v._scene.filter(x => x !== id);
    const rule2 = JSON.parse(JSON.stringify(v._rule));
    for (const k of Object.keys(rule2)) {
      rule2[k] = rule2[k].filter(x => x !== id);
      if (!rule2[k].length) delete rule2[k];
    }
    let direct = 0, boxes = 0;
    for (const other of scene2) {
      if (U.canPick(v._scene, v._rule, other)) continue;
      if (!U.canPick(scene2, rule2, other)) continue;
      if (U.isBoxMapItem(boxCfg, other)) boxes++;
      else {
        const od = v._nodeMap[other];
        if (od && cur[od.type]) direct++;
      }
    }
    out.push([id, nd.type, direct, boxes]);
  }
  return { ok: true, expose: out };
}
"""

PICK_JS = "(id) => {" + _HELP + r"""
  const node = live('module_ActTidyRoomGame');
  const P = proxyOf(node);
  const v = P && P.currentView;
  if (!v) return { ok: false, reason: 'no-view' };
  try { v._pickItemById(id); return { ok: true }; } catch (e) { return { ok: false, reason: String(e) }; }
}
"""

OPEN_PANEL_JS = "() => {" + _HELP + r"""
  if (live('module_ActTidyRoomGame')) return { state: 'game' };
  if (live('module_ActTidyRoomPanel')) return { state: 'panel' };
  // 面板只能挂在活动场景（PActScene）下：没进场景先压场景，进了再 show 面板
  let cur = '';
  try { cur = G.uiMgr.curModule ? (G.uiMgr.curModule.__classPath || '') : ''; } catch (e) {}
  const shell = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell');
  let inAct = false;
  if (shell) shell.children.forEach(c => { if (c.name === 'PActScene' && c.activeInHierarchy) inAct = true; });
  if (cur.indexOf('PActScene') >= 0) {
    window.__tidyPanelErr = null;
    try {
      G.uiMgr.show('act/tidyRoom/ActTidyRoomPanel', {
        cb: function (e) { window.__tidyPanelErr = e ? String(e) : ''; },
      });
      return { state: 'show' };
    } catch (e) { return { state: 'err', reason: String(e) }; }
  }
  if (inAct) return { state: 'waiting' };
  try { G.uiStack.push('PActScene', { data: { id: 5605 } }); return { state: 'push' }; }
  catch (e) { return { state: 'err', reason: String(e) }; }
}
"""

BEGIN_JS = "() => {" + _HELP + r"""
  const P = proxyOf(live('module_ActTidyRoomPanel'));
  if (!P || typeof P._tap_btn_begin !== 'function') return { ok: false, reason: 'panel-not-ready' };
  try { P._tap_btn_begin(); return { ok: true }; } catch (e) { return { ok: false, reason: String(e) }; }
}
"""

RESULT_CLOSE_JS = "() => {" + _HELP + r"""
  const n = live('module_ActTidyRoomResultDlg');
  if (!n) return { ok: true, gone: true };
  const comp = (n._components || []).find(c => c._proxy);
  try {
    if (comp && comp.uiId) G.uiMgr.close(comp.uiId);
    else G.uiMgr.close('ActTidyRoomResultDlg');
    return { ok: true };
  } catch (e) { return { ok: false, reason: String(e) }; }
}
"""

RESCUE_JS = "() => {" + _HELP + r"""
  const P = proxyOf(live('module_ActTidyRoomRescueDlg'));
  if (!P) return { ok: false, reason: 'no-dlg' };
  let cost = 0, have = 0, ad = false;
  try { cost = Number(P.d._costCount) || 0; have = Number(P.d._hasCount) || 0; ad = !!P.d._showAd; } catch (e) {}
  if (cost > 0 && have >= cost && typeof P._tap_btn_rescue === 'function') {
    try { P._tap_btn_rescue(); return { ok: true, via: 'coin', cost }; } catch (e) {}
  }
  if (ad && typeof P._tap_btn_ad === 'function') {
    try { P._tap_btn_ad(); return { ok: true, via: 'ad' }; } catch (e) {}
  }
  try { P._tap_btn_end(); return { ok: true, via: 'end' }; } catch (e) { return { ok: false, reason: String(e) }; }
}
"""

HELP_CLOSE_JS = "() => {" + _HELP + r"""
  const P = proxyOf(live('module_ActTidyRoomHelpDlg'));
  if (!P) return { ok: false, reason: 'no-dlg' };
  for (const fn of ['_tap_btn_close', 'close']) {
    if (typeof P[fn] === 'function') { try { P[fn](); return { ok: true, via: fn }; } catch (e) {} }
  }
  return { ok: false, reason: 'no-close' };
}
"""

# 结束当前图：直接走游戏自己的 gameOver 结算
SETTLE_JS = "() => {" + _HELP + r"""
  const P = proxyOf(live('module_ActTidyRoomGame'));
  if (!P) return { ok: false, reason: 'no-game' };
  if (P._settled) return { ok: true, already: true };
  if (typeof P._settleGame !== 'function') return { ok: false, reason: 'no-settle' };
  try { P._settleGame(); return { ok: true }; } catch (e) { return { ok: false, reason: String(e) }; }
}
"""

# 收尾：关掉所有活动弹窗并逐层退回花园主界面
EXIT_JS = "async () => {" + _HELP + r"""
  const out = { closed: [], pops: 0 };
  // 活动弹窗都要按 uiId 关（G.uiMgr.close 传模块名找不到 home 场景里的 show 模块）
  const dlgNames = ['module_ActTidyRoomGame', 'module_ActTidyRoomResultDlg',
                    'module_ActTidyRoomRescueDlg', 'module_ActTidyRoomHelpDlg',
                    'module_ActTidyRoomExitConfirmDlg', 'module_ActTidyRoomItemUseDlg',
                    'module_ActTidyRoomPanel'];
  for (const nm of dlgNames) {
    const n = live(nm);
    if (!n) continue;
    const comp = (n._components || []).find(c => c._proxy);
    if (!comp || !comp.uiId) continue;
    try { G.uiMgr.close(comp.uiId); out.closed.push(nm); } catch (e) {}
  }
  const home = () => {
    const shell = cc.find('Canvas/root/safeRoot/uiStage/contentSceneShell');
    let ok = false;
    if (shell) shell.children.forEach(c => { if (c.name === 'PHomeScene' && c.activeInHierarchy) ok = true; });
    return ok;
  };
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  for (let i = 0; i < 5; i++) {
    if (home()) break;
    try { G.uiStack.pop(); out.pops++; }
    catch (e) {
      try { G.uiMgr.pop(); out.pops++; } catch (e2) { break; }
    }
    await sleep(600);
  }
  out.home = home();
  return out;
}
"""


# --------------------------------------------------------------------------
# 状态文件 / 进程管理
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


def _log(msg: str) -> None:
    try:
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        with LOG_FILE.open("a", encoding="utf-8") as fh:
            fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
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
    running = bool(d.get("running")) and bool(pid) and _pid_alive(pid)
    d["running"] = bool(running)
    d["ok"] = True
    return d


def start(games: int = 0) -> dict:
    st = status()
    if st.get("running"):
        return {"ok": True, "msg": "已经在运行", **st}
    STOP_FILE.unlink(missing_ok=True)
    py = str(ROOT.parent / ".venv" / "bin" / "python")
    if not Path(py).exists():
        py = sys.executable
    p = subprocess.Popen(
        [py, str(Path(__file__).resolve()), "run", "--games", str(max(0, int(games)))],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    _write_state(running=True, pid=p.pid, phase="启动中", note="", picks=0, revives=0,
                 games_plan=max(0, int(games)), games_done=0, score=0, tot=0, vit=None)
    return {"ok": True, "msg": "已开始", **status()}


def stop() -> dict:
    """写停止标记，让脚本自己结算收尾；超时再强杀"""
    STOP_FILE.write_text("1", encoding="utf-8")
    d = _read_state()
    pid = int(d.get("pid") or 0)
    # 收尾要「结算当前图 + 关结果框 + 退回主界面」，最多十几秒，等久一点再强杀
    for _ in range(120):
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

def _choose(st: dict, expose: list | None):
    """返回要点的物品 id；None 表示当前没有安全的可点目标"""
    baskets = st.get("baskets") or []
    cur = {b[0] for b in baskets}
    cfg = st.get("cfg") or []
    cidx = int(st.get("collectIdx") or 0)
    future = {}
    for i in range(cidx, len(cfg)):
        t = cfg[i][0]
        future.setdefault(t, i - cidx)
    slots = int(st.get("slots") or 0)
    cap = int(st.get("cap") or 5)
    cands = st.get("cands") or []

    direct = [c for c in cands if not c[2] and c[1] in cur]
    if direct:
        return direct[0][0]

    boxes = [c for c in cands if c[2]]
    if boxes:
        return boxes[0][0]

    # 槽位只剩 1 个空位时不再垫新类型（填满立即判负），只接受能入箱的
    free_after = cap - slots - 1
    pool = [c for c in cands if not c[2]]
    if not pool:
        return None

    exp = {e[0]: e for e in (expose or [])}

    def score(c):
        s = 0.0
        e = exp.get(c[0])
        if e:
            s += e[2] * 100 + e[3] * 25
        if c[1] in future:
            s += 30 - min(future[c[1]], 12)
        return s

    if free_after < SLOT_KEEP_FREE:
        # 已经在极限：只有当点掉它能立刻露出可入箱杂物/宝箱时才搏一次
        risky = [c for c in pool if exp.get(c[0]) and (exp[c[0]][2] or exp[c[0]][3])]
        if not risky:
            return None
        risky.sort(key=score, reverse=True)
        return risky[0][0]

    pool.sort(key=score, reverse=True)
    return pool[0][0]


# --------------------------------------------------------------------------
# 主循环
# --------------------------------------------------------------------------

def _pick_page(browser):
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


def run(games: int = 0) -> None:
    from playwright.sync_api import sync_playwright

    STOP_FILE.unlink(missing_ok=True)
    _write_state(running=True, pid=os.getpid(), phase="连接游戏", games_plan=games,
                 games_done=0, picks=0, revives=0, score=0, tot=0, note="")
    _log(f"启动：计划 {games} 局（0=体力用完为止）")

    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP, timeout=20000)
        done = 0
        picks = 0
        revives = 0
        map_revives = 0
        last_map = None
        stall_since = time.time()
        start_tries = 0
        idle_start = 0.0

        def ev(page, js, arg=None):
            try:
                return page.evaluate(js, arg)
            except Exception as e:
                return {"ok": False, "reason": str(e)[:200]}

        def stop_all(page, note=""):
            """结算当前图 → 关弹窗 → 退回主界面（结果框/活动界面可能异步再冒出来，多收几遍）"""
            try:
                page.evaluate(SETTLE_JS)
                for _ in range(12):
                    time.sleep(0.8)
                    s = page.evaluate(STATE_JS) or {}
                    if s.get("result"):
                        page.evaluate(RESULT_CLOSE_JS)
                        time.sleep(0.8)
                        s = page.evaluate(STATE_JS) or {}
                        if not s.get("result"):
                            break
                for _ in range(3):
                    page.evaluate(EXIT_JS)
                    time.sleep(1.2)
                    s = page.evaluate(STATE_JS) or {}
                    if not (s.get("game") or s.get("panel") or s.get("result")):
                        break
            except Exception:
                pass
            _write_state(phase="已停止", note=note, running=False, pid=0)
            _log(f"停止：{note}")

        try:
            while not STOP_FILE.exists():
                page = _pick_page(browser)
                if page is None:
                    _write_state(phase="等待游戏页面", note="找不到游戏页面")
                    time.sleep(1.5)
                    continue
                st = ev(page, STATE_JS)
                if not st.get("ok"):
                    _write_state(phase="等待游戏就绪", note=st.get("reason") or "")
                    time.sleep(1.5)
                    continue

                vit = st.get("vit")
                cost = int(st.get("cost") or 1)
                _write_state(phase="运行中", games_done=done, picks=picks, revives=revives,
                             score=st.get("score"), tot=st.get("tot"), vit=vit,
                             box=st.get("box"), mode=st.get("mode"), mapId=st.get("mapId"),
                             remain=st.get("remain"), note="")

                # 1) 结算弹窗：记分并关闭（关闭后游戏会自动开下一张图）
                if st.get("result"):
                    r = ev(page, "() => {" + _HELP + r"""
                      const P = proxyOf(live('module_ActTidyRoomResultDlg'));
                      if (!P || !P.d) return {};
                      return { score: P.d.score, r1: P.d.rwdNum, r2: P.d.rwdNum2, clear: !!P.d.isClear };
                    }
                    """)
                    ev(page, RESULT_CLOSE_JS)
                    done += 1
                    _write_state(games_done=done, last_result=r if isinstance(r, dict) else {})
                    _log(f"第 {done} 张图结算：{r}")
                    time.sleep(1.6)
                    if games and done >= games:
                        stop_all(page, note=f"计划 {games} 局已完成")
                        break
                    continue

                # 2) 复活弹窗
                if st.get("rescue"):
                    m = st.get("mapId")
                    if last_map != m:
                        last_map = m
                        map_revives = 0
                    if map_revives >= MAX_REVIVE_PER_MAP:
                        ev(page, "() => {" + _HELP + r"""
                          const P = proxyOf(live('module_ActTidyRoomRescueDlg'));
                          if (P && typeof P._tap_btn_end === 'function') { try { P._tap_btn_end(); } catch (e) {} }
                          return { ok: true };
                        }
                        """)
                        _write_state(note="单图复活次数过多，改为结算")
                        time.sleep(2.0)
                        continue
                    r = ev(page, RESCUE_JS)
                    map_revives += 1
                    revives += 1
                    _log(f"复活（{r.get('via')}）：第 {map_revives} 次，图 {m}")
                    _write_state(revives=revives, note=f"复活 {r.get('via')}")
                    time.sleep(2.2)
                    continue

                # 3) 说明弹窗遮挡
                if st.get("help"):
                    ev(page, HELP_CLOSE_JS)
                    time.sleep(0.6)
                    continue

                # 4) 不在对局：打开活动面板并开局
                if not st.get("game"):
                    map_revives = 0
                    if games and done >= games:
                        stop_all(page, note=f"计划 {games} 局已完成")
                        break
                    if st.get("panel"):
                        r = ev(page, BEGIN_JS)
                        time.sleep(2.4)
                        st2 = ev(page, STATE_JS)
                        if (st2 or {}).get("game"):
                            start_tries = 0
                            stall_since = time.time()
                            _write_state(phase="对局中", note="")
                            time.sleep(1.2)
                            continue
                        start_tries += 1
                        _write_state(note="开局未成功，重试中")
                        if start_tries >= 8:
                            stop_all(page, note="开局失败：活动面板/接口无响应")
                            break
                        time.sleep(2.0)
                        continue
                    # 进活动场景 → 打开面板（场景/prefab 都是异步加载，轮询等它出现）
                    deadline = time.time() + 25
                    while time.time() < deadline and not STOP_FILE.exists():
                        s2 = ev(page, STATE_JS) or {}
                        if s2.get("game") or s2.get("panel"):
                            break
                        r = ev(page, OPEN_PANEL_JS) or {}
                        if r.get("state") == "err":
                            _write_state(note=f"打开活动失败：{r.get('reason')}")
                        time.sleep(0.9)
                    s2 = ev(page, STATE_JS) or {}
                    if s2.get("game"):
                        start_tries = 0
                        stall_since = time.time()
                        _write_state(phase="对局中", note="")
                        time.sleep(1.0)
                        continue
                    if not s2.get("panel"):
                        start_tries += 1
                        _write_state(note="活动面板加载中，等待…")
                        if start_tries >= 10:
                            stop_all(page, note="活动面板长时间未就绪，停止自动游玩")
                            break
                        time.sleep(1.0)
                        continue
                    continue

                # 5) 体力不足：结算退出
                if vit is not None and int(vit) < cost:
                    stop_all(page, note=f"体力不足（{vit} < {cost}）")
                    break

                # 6) 等待动画结束
                if st.get("busy"):
                    time.sleep(0.35)
                    continue

                cands = st.get("cands") or []
                if not cands:
                    # 可能还有未露出的宝箱需要收集：稍等，长时间无解则结算
                    if time.time() - stall_since > 25:
                        stop_all(page, note="本图无可点物品，结算")
                        break
                    time.sleep(0.8)
                    continue

                # 需要预判时才做模拟，平时少一次页面往返
                need_expose = not any((not c[2] and c[1] in {b[0] for b in (st.get("baskets") or [])})
                                      for c in cands) and not any(c[2] for c in cands)
                expose = None
                if need_expose:
                    ep = ev(page, EXPOSE_JS)
                    expose = (ep or {}).get("expose")
                    if expose is None:
                        expose = []

                pick = _choose(st, expose)
                if pick is None:
                    if time.time() - stall_since > 25:
                        stop_all(page, note="无法继续（槽位将满），结算本图")
                        break
                    time.sleep(0.8)
                    continue

                r = ev(page, PICK_JS, pick)
                if not r.get("ok"):
                    _write_state(note=f"点击失败：{r.get('reason')}")
                    time.sleep(1.0)
                    continue
                picks += 1
                before = int(st.get("remain") or 0)
                for _ in range(24):
                    time.sleep(0.3)
                    s2 = ev(page, STATE_JS)
                    if not (s2 or {}).get("busy") and (int((s2 or {}).get("remain") or 0) < before
                                                       or (s2 or {}).get("result") or (s2 or {}).get("rescue")):
                        break
                stall_since = time.time()
                _write_state(picks=picks, remain=(s2 or {}).get("remain"), score=(s2 or {}).get("score"))
                time.sleep(random.uniform(*PICK_PACE))
        except Exception as e:
            _log(f"运行异常：{e!r}")
        finally:
            # 用户点停止：结算当前图、关弹窗、退回花园主界面，别把全屏活动界面留在游戏里
            try:
                if STOP_FILE.exists():
                    page = _pick_page(browser)
                    if page is not None:
                        stop_all(page, note="用户停止")
            except Exception as e:
                _log(f"收尾失败：{e!r}")
            _write_state(running=False, pid=0, phase="已停止")



def main() -> int:
    args = sys.argv[1:]
    cmd = args[0] if args else "status"
    games = 0
    if "--games" in args:
        try:
            games = max(0, int(args[args.index("--games") + 1]))
        except (IndexError, ValueError):
            games = 0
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
