#!/usr/bin/env python3
"""《喵铺消消》自动游玩 —— 由 Web 控制台「游戏」页签调用

    .venv/bin/python webui/meow_shop.py start
    .venv/bin/python webui/meow_shop.py stop
    .venv/bin/python webui/meow_shop.py status

玩法：3×6 个货柜，每个货柜顶层货箱最多放 3 件商品；
把同一款商品凑满 3 件即消掉，全部消完过关（每局 180 秒）。

实现说明：
    游戏画布在 iframe 内且会被缩放，用屏幕坐标点击必然偏移（早期版本因此一步都没落子、
    分数恒 0）。这里改为直接调用棋盘代理的 touchBegin / touchEnd，用棋盘本地坐标选中
    与落子，走的是游戏自己的校验、消除与 gameSync 流程，不需要任何坐标换算。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
STATE_FILE = ROOT / "meow_state.json"
STOP_FILE = ROOT / "meow.stop"
CDP = "http://127.0.0.1:9222"

# 公共 JS：定位节点 / 取活动
_HELP = r"""
  const f = document.getElementById('game-iframe');
  if (!f) return { ok: false, reason: 'no-iframe' };
  const W = f.contentWindow;
  const cc = W && W.cc, G = W && W.G, U = G && G.CabinetElimUT;
  if (!cc || !G || !U) return { ok: false, reason: 'game-booting' };
  const find = (nm) => {
    let hit = null;
    const walk = (n, d) => {
      if (!n || d > 60 || hit) return;
      if (n.name === nm) { hit = n; return; }
      (n.children || []).forEach(k => walk(k, d + 1));
    };
    walk(cc.director.getScene(), 0);
    return hit;
  };
  const proxyOf = (n) => {
    if (!n) return null;
    const c = (n._components || []).find(x => x._proxy);
    return c ? c._proxy : null;
  };
"""

STATE_JS = "() => {" + _HELP + r"""
  const out = { ok: true };
  const scene = cc.director.getScene();
  out.scene = scene ? scene.name : null;
  const panel = find('module_ActCabinetElimPanel');
  const layer = find('module_ActCabinetElimGameLayer');
  const game = find('CabinetElimGame');
  out.panel = !!panel && panel.activeInHierarchy;
  out.game = !!layer && layer.activeInHierarchy;
  out.settle = false;
  const sd = find('module_ActCabinetElimSettleDlg');
  out.settle = !!sd && sd.activeInHierarchy;
  if (layer) {
    const L = proxyOf(layer);
    if (L) {
      out.canOp = L.d ? !!L.d.canOp : null;
      out.time = L._gameLeftSec;
      out.addTime = !!L._isShowingAddTime;
      out.settling = !!L._isSettling;
      out.result = !!L._isShowingResult;
      out.score = Math.max(Number(L._curScore) || 0, (L.d && Number(L.d._score)) || 0);
      out.value = L.d ? L.d._value : null;
    }
  }
  const gameNode = find('CabinetElimGame');
  const p = gameNode ? proxyOf(gameNode) : null;
  if (p) { try { out.tot = U.countCellTot(p.maps); } catch (e) {} }
  try {
    const act = U.getActCtrl();
    out.vit = act ? Number(act.getBagItem(U.getVitId())) || 0 : null;
  } catch (e) {}
  try { out.state = U.getGameState(); } catch (e) {}
  try { out.rate = U.getCurRate(); } catch (e) {}
  return out;
}"""

OPEN_PANEL_JS = "() => {" + _HELP + r"""
  const panel = find('module_ActCabinetElimPanel');
  if (panel && panel.activeInHierarchy) return { ok: true, panel: true };
  // 活动面板在 UI 配置里注册名为 ActCabinetElimPanel；两种写法都试一遍
  try { G.uiMgr.show('ActCabinetElimPanel'); } catch (e) {}
  try { G.uiMgr.show('wgts/act/cabinet/ActCabinetElimPanel'); } catch (e) {}
  return { ok: true, opened: true };
}"""

BEGIN_JS = "() => {" + _HELP + r"""
  const panel = find('module_ActCabinetElimPanel');
  const p = proxyOf(panel);
  if (!p || typeof p._tap_btn_begin !== 'function') return { ok: false, error: '活动面板未就绪' };
  try { p._tap_btn_begin(); return { ok: true }; }
  catch (e) { return { ok: false, error: '开局失败：' + e }; }
}"""

# 时间耗尽弹出「加时」：不领广告/不花道具，直接放弃本局并结算
ADD_TIME_JS = "() => {" + _HELP + r"""
  const dlg = find('module_ActCabinetElimAddTimeDlg');
  const dp = proxyOf(dlg);
  if (dlg && dlg.activeInHierarchy && dp && typeof dp._tap_btn_settle === 'function') {
    try { dp._tap_btn_settle(); return { ok: true, settled: true }; } catch (e) {}
  }
  const layer = find('module_ActCabinetElimGameLayer');
  const L = proxyOf(layer);
  if (L && typeof L.settleGameEnd === 'function') {
    try { L.settleGameEnd(); return { ok: true, settled: true }; } catch (e) {}
  }
  return { ok: true, settled: false };
}"""

# 结算弹窗关闭 / 结算后退出对局层
CLOSE_SETTLE_JS = "() => {" + _HELP + r"""
  const dlg = find('module_ActCabinetElimSettleDlg');
  const dp = proxyOf(dlg);
  if (dlg && dlg.activeInHierarchy) {
    for (const fn of ['_tap_maskNode', '_tap_btn_close', '_tap_btn_ok', '_tap_btn_confirm', 'close']) {
      try {
        if (dp && typeof dp[fn] === 'function') { dp[fn](); return { ok: true, closed: fn }; }
      } catch (e) {}
    }
    return { ok: true, closed: null };
  }
  const layer = find('module_ActCabinetElimGameLayer');
  if (layer && layer.activeInHierarchy) {
    try { G.uiMgr.pop(); return { ok: true, popped: true }; } catch (e) {}
  }
  return { ok: true, none: true };
}"""

# 主动结束本局（无步可走时）：走游戏自己的 settleGameEnd（会调 gameOver 结算）
END_GAME_JS = "() => {" + _HELP + r"""
  const layer = find('module_ActCabinetElimGameLayer');
  const L = proxyOf(layer);
  if (L && typeof L.settleGameEnd === 'function') {
    try { L.settleGameEnd(); return { ok: true }; } catch (e) { return { ok: false, error: String(e) }; }
  }
  return { ok: false, error: '不在对局中' };
}"""

# 读棋盘、选一步、用游戏内部触摸流程落子
# ctx: { avoid: 上一步（防立即回退）, endgame: 是否处于最后时刻,
#        recent: 最近几步走过的走法（"srcL:srcIdx>dstL:dstIdx"，防止重复移动） }
MOVE_JS = "(ctx) => {" + _HELP + r"""
  const avoid = (ctx && ctx.avoid) || null;
  const endgame = !!(ctx && ctx.endgame);
  const game = find('CabinetElimGame');
  const p = game ? proxyOf(game) : null;
  if (!p) return { ok: false, error: '棋盘未就绪' };

  const D = G.CabinetElimDefine;
  const lw = D.LOCKER_W, lh = D.LOCKER_H, bw = D.BOX_W, cols = p.col;  // cols=3 列，p.row=6 行
  const pos = (lIdx, idx) => {
    const pp = lIdx % cols, dd = Math.floor(lIdx / cols);
    const hh = (lw - bw) >> 1, u = hh - lw / 2;
    return new cc.Vec2(-p._halfW + pp * lw + lw / 2 + u + (idx + 0.5) * p.cellW,
                       p._halfH - dd * lh - lh / 2);
  };

  // 收集每个可用货柜顶层货箱的格子
  const tops = [];
  const maps = p.maps || [];
  for (let i = 0; i < maps.length; i++) {
    const m = maps[i];
    if (!m || m.locked || m.web) continue;
    const boxes = m.boxes || [];
    const top = boxes.length ? boxes[boxes.length - 1] : null;
    // depth = 该货柜的货箱层数：>1 表示背后还有物品，=1 表示只剩最后一层
    // nextCells = 紧挨着的下一层货箱里的物品类型（顶层清空后才会露出来）
    const next = boxes.length >= 2 ? boxes[boxes.length - 2] : null;
    tops.push({ lIdx: i, depth: boxes.length,
                cells: top ? (top.cells || []).map(c => ({ idx: c.idx, type: c.type })) : [],
                nextCells: next ? (next.cells || []).map(c => c.type) : [] });
  }
  const emptyIdx = (cells) => {
    for (let i = 0; i < 3; i++) if (!cells.some(c => c.idx === i)) return i;
    return -1;
  };

  const isReverse = (src, dst) => !!(avoid && avoid.src && avoid.dst &&
      avoid.src.lIdx === dst.lIdx && avoid.src.idx === dst.idx &&
      avoid.dst.lIdx === src.lIdx && avoid.dst.idx === src.idx);

  const hasDeep = tops.some(t => t.depth > 1);   // 是否还有背后带下层货箱的架子
  // 只剩最后一层「且这一层还有物品」的架子：还有更深层的架子待处理时，不再给它做来回挪动
  // （空货箱仍可接收腾层物品；全部架子都只剩最后一层时必须走正常消除，否则无法收尾）
  const lastOnly = (t) => hasDeep && t.depth === 1 && t.cells.length > 0;

  const cands = [];
  // 最后时刻：优先操作「背后还有货箱」的架子，少碰只剩一层货箱的架子。
  // 只剩一层的架子放入杂项后很难再凑齐，来回挪动会形成死循环。
  const depthBonus = (a, b) => {
    if (!endgame) return 0;
    return (a.depth > 1 ? 25 : 0) + (b.depth > 1 ? 25 : 0);
  };
  // 处理顺序：背后还有货箱的架子优先（优先把它们的物品挪出去露出下层），
  // 只剩最后一层的架子排在后面
  const layerPrio = (a, b) => (a.depth > 1 ? 60 : 0) + (b.depth > 1 ? 20 : 0);
  const keyOf = (src, dst) => src.lIdx + ':' + src.idx + '>' + dst.lIdx + ':' + dst.idx;
  const recentSet = new Set((ctx && ctx.recent) || []);
  const add = (sc, src, dst, kind, same) => {
    if (isReverse(src, dst)) return;   // 禁止马上把上一步倒回去
    if (recentSet.has(keyOf(src, dst))) return;   // 最近走过的同一步不再重复
    cands.push({ sc, src, dst, kind, same });
  };

  // 一步能成的：凑满 3 件消除 > 凑成 2 件 > 放进空货箱
  for (const a of tops) {
    if (!a.cells.length) continue;
    for (const c of a.cells) {
      for (const b of tops) {
        if (b.lIdx === a.lIdx) continue;            // 同一货柜内挪动永远凑不出新组合
        if (b.cells.length >= 3) continue;
        const slot = emptyIdx(b.cells);
        if (slot < 0) continue;
        const same = b.cells.filter(x => x.type === c.type).length;
        const dist = Math.abs(b.lIdx - a.lIdx) * 0.01;
        const db = depthBonus(a, b);
        const prio = layerPrio(a, b);
        const src = { lIdx: a.lIdx, idx: c.idx, type: c.type };
        const dst = { lIdx: b.lIdx, idx: slot };
        if (same >= 2) {
          add(1000 - dist + db + prio, src, dst, 'elim', same);
        } else if (same === 1) {
          // 只剩最后一层的架子不再接收「拼 2 件」：塞进去的杂项很难再消化
          if (!lastOnly(b)) add(300 - dist + db + prio, src, dst, 'pair', same);
        } else if (b.cells.length === 0) {
          // 只剩最后一层的架子不参与无意义的「放到空箱」来回挪动
          if (!lastOnly(a) && !lastOnly(b)) add(120 - dist + db + prio, src, dst, 'empty', same);
        }
      }
    }
  }

  // 解死锁：满箱是「2 件同款 A + 1 件杂项 X」。此时 A 的第三件放不进来，
  // 先把 X 挪到别处腾出一格；下一轮就能把另一货柜的 A 补进来凑 3 件消除。
  for (const b of tops) {
    if (b.cells.length !== 3) continue;
    if (lastOnly(b)) continue;          // 只剩最后一层的满箱不再腾位倒腾
    const cnt = {};
    for (const c of b.cells) cnt[c.type] = (cnt[c.type] || 0) + 1;
    for (const key in cnt) {
      if (cnt[key] !== 2) continue;
      const aType = Number(key);
      const x = b.cells.find(c => c.type !== aType);
      if (!x) continue;
      // 别的货柜顶层必须还有同款 A 可补，否则腾位也没意义
      let hasA = false;
      for (const o of tops) {
        if (o.lIdx === b.lIdx) continue;
        if (o.cells.some(c => c.type === aType)) { hasA = true; break; }
      }
      if (!hasA) continue;
      for (const c2 of tops) {
        if (c2.lIdx === b.lIdx) continue;
        const slot2 = emptyIdx(c2.cells);
        if (slot2 < 0) continue;
        const sameX = c2.cells.filter(z => z.type === x.type).length;
        if (lastOnly(c2) && sameX < 2) continue;   // 不把杂项塞进只剩最后一层的架子
        let sc = 650 - Math.abs(c2.lIdx - b.lIdx) * 0.01;
        if (sameX >= 2) sc += 200;          // 顺手把 X 也消掉
        else if (sameX === 1) sc += 60;
        else if (c2.cells.length === 0) sc += 30;
        sc += depthBonus(b, c2) + layerPrio(b, c2);
        add(sc, { lIdx: b.lIdx, idx: x.idx, type: x.type },
                { lIdx: c2.lIdx, idx: slot2 }, 'unblock', sameX);
      }
    }
  }

  // 解层叠死锁（终局最常见）：架子 A 顶层放着物品 A、下面一层是物品 B；
  // 另一个架子顶层放着 B、下面一层是 A。这时无论怎么拼都消不掉。
  // 正确走法：先把顶层 A 挪到一个空架子（腾空当前货箱 → 露出下面的 B），
  // 再消 B，最后消 A。这里专门为「把上层物品挪到空架子」的步骤加分。
  for (const a of tops) {
    if (a.depth < 2 || a.cells.length !== 1) continue;   // 只有顶层只剩这一件时才挪得开
    const c = a.cells[0];
    let useful = false, cross = false;
    for (const b of tops) {
      if (b.lIdx === a.lIdx) continue;
      // 挪走后露出的下层物品，得能和别的货柜顶层拼上才有意义
      if (!a.nextCells.some(t => b.cells.some(x => x.type === t))) continue;
      useful = true;
      // 双向压层：对方下层正好是当前要挪走的类型（挪走后对方也能露出同款）
      if (b.nextCells.some(t => t === c.type)) {
        cross = true;
        break;
      }
    }
    if (!useful) continue;
    const base = cross ? 950 : (endgame ? 520 : 0);
    if (!base) continue;
    for (const z of tops) {
      if (z.lIdx === a.lIdx || z.depth < 1 || z.cells.length !== 0) continue; // 必须挪到空架子
      if (lastOnly(z)) continue;   // 只剩最后一层的架子不接收腾层物品
      const src = { lIdx: a.lIdx, idx: c.idx, type: c.type };
      const dst = { lIdx: z.lIdx, idx: 0 };
      if (isReverse(src, dst)) continue;
      add(base - Math.abs(z.lIdx - a.lIdx) * 0.01, src, dst, 'park', 0);
    }
  }

  if (!cands.length) return { ok: true, move: null, changed: false,
                              sig: JSON.stringify(p.maps), tot: U.countCellTot(p.maps) };
  cands.sort((m, n) => n.sc - m.sc);
  let best = cands[0];

  const sp = pos(best.src.lIdx, best.src.idx);
  const dp = pos(best.dst.lIdx, best.dst.idx);
  const chk1 = p.getSltInfo(sp), chk2 = p.getSltInfo(dp);
  if (!chk1 || !chk2 || chk1.lIdx !== best.src.lIdx || chk1.idx !== best.src.idx
      || chk2.lIdx !== best.dst.lIdx || chk2.idx !== best.dst.idx) {
    return { ok: true, move: null, tot: U.countCellTot(p.maps), error: '坐标校验失败' };
  }
  const before = JSON.stringify(p.maps);
  p.touchBegin(sp);
  const sel = p._sltItem ? { lIdx: p._sltItem.lIdx, idx: p._sltItem.idx } : null;
  p.touchEnd(dp);
  const after = JSON.stringify(p.maps);

  const layer = find('module_ActCabinetElimGameLayer');
  const L = layer ? proxyOf(layer) : null;
  return {
    ok: true, move: best, sel,
    changed: after !== before,
    sig: after,                       // 布局指纹：供主循环检测重复局面（死循环）
    tot: U.countCellTot(p.maps),
    value: L && L.d ? L.d._value : null,
    score: L ? Math.max(Number(L._curScore) || 0, (L.d && Number(L.d._score)) || 0) : null,
    time: L ? L._gameLeftSec : null,
    canOp: L && L.d ? !!L.d.canOp : null,
    state: (() => { try { return U.getGameState(); } catch (e) { return null; } })(),
  };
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
                 games_plan=max(1, int(games)), games_done=0, moves=0, score=0, last={})
    return {"ok": True, "msg": "已开始", **status()}


def stop() -> dict:
    STOP_FILE.write_text("1", encoding="utf-8")
    d = _read_state()
    pid = int(d.get("pid") or 0)
    for _ in range(10):
        if not pid or not _pid_alive(pid):
            break
        time.sleep(0.2)
    if pid and _pid_alive(pid):
        try:
            os.kill(pid, 15)
        except Exception:
            pass
    _write_state(running=False, phase="已停止", pid=0)
    return {"ok": True, "msg": "已停止", **status()}


# --------------------------------------------------------------------------
# 自动游玩主循环
# --------------------------------------------------------------------------

def _pick_page(browser):
    """选一个已加载游戏 iframe 的页面；优先 cc/G 已就绪的。"""
    fallback = None
    for ctx in browser.contexts:
        for pg in ctx.pages:
            if "xjskp" not in (pg.url or ""):
                continue
            try:
                info = pg.evaluate(
                    "() => { const f=document.getElementById('game-iframe');"
                    " return { has: !!f, ready: !!(f && f.contentWindow && f.contentWindow.cc && f.contentWindow.G) }; }"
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
                 games_plan=games, games_done=0, moves=0, score=0, last={}, note="")
    with sync_playwright() as pw:
        browser = pw.chromium.connect_over_cdp(CDP, timeout=20000)

        moves = 0
        done = 0
        in_game = False
        no_move = 0
        dead = 0
        panel_wait = 0
        avoid = None
        last_value = -1
        no_elim = 0
        recent_moves = []   # 最近几步「没有消除进展」的走法，防止重复移动
        sig_hist = []       # 最近的布局指纹，用于检测绕圈死循环

        def ev(page, js, arg=None):
            """页面导航/重载时 evaluate 会抛异常，统一兜底。"""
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
                             score=st.get("score") or 0, note="",
                             last={"vit": st.get("vit"), "score": st.get("score"),
                                   "time": st.get("time"), "state": st.get("state"),
                                   "tot": st.get("tot"), "scene": st.get("scene")})

                # 1) 加时弹窗：直接放弃本局
                if st.get("addTime"):
                    ev(page, ADD_TIME_JS)
                    time.sleep(1.0)
                    continue

                # 2) 结算弹窗
                if st.get("settle"):
                    ev(page, CLOSE_SETTLE_JS)
                    time.sleep(1.0)
                    continue

                # 3) 不在对局：计数并准备下一局
                if not st.get("game"):
                    if in_game:
                        in_game = False
                        done += 1
                        _write_state(games_done=done, moves=moves)
                    if done >= games:
                        break
                    vit = st.get("vit")
                    if vit is not None and vit < 1:
                        _write_state(note="体力不足，结束")
                        break
                    ev(page, OPEN_PANEL_JS)
                    time.sleep(0.6)
                    begin = ev(page, BEGIN_JS)
                    if not begin.get("ok"):
                        panel_wait += 1
                        if panel_wait >= 8:
                            _write_state(note="活动面板打不开：游戏主界面内容可能未加载完，请刷新游戏页面后重试")
                            time.sleep(8.0)
                        else:
                            _write_state(note=begin.get("error") or "开局失败")
                            time.sleep(2.0)
                        continue
                    panel_wait = 0
                    avoid = None
                    last_value = -1
                    no_elim = 0
                    recent_moves = []
                    sig_hist = []
                    _write_state(phase="已开局，等待可操作")
                    time.sleep(2.4)
                    continue

                in_game = True

                # 4) 对局已结束但还没弹结算：等界面
                if st.get("state") != 1 or st.get("settling"):
                    dead += 1
                    if dead > 30:
                        ev(page, CLOSE_SETTLE_JS)
                        dead = 0
                    time.sleep(0.5)
                    continue
                dead = 0

                # 5) 不可操作：等待就绪
                if not st.get("canOp"):
                    no_move += 1
                    if no_move >= 40:
                        ev(page, END_GAME_JS)
                        no_move = 0
                        time.sleep(1.2)
                    else:
                        time.sleep(0.3)
                    continue
                no_move = 0

                # 6) 走一步
                # 最后时刻（剩余时间 ≤30 秒或棋盘所剩物品 ≤9）优先操作背后还有货箱的架子，
                # 少碰只剩一层货箱的架子，避免物品在空架子间来回挪动形成死循环
                tm_left = st.get("time")
                tot_left = st.get("tot")
                endgame = bool((tm_left is not None and tm_left <= 30)
                               or (tot_left is not None and tot_left <= 9))
                r = ev(page, MOVE_JS, {"avoid": avoid, "endgame": endgame,
                                       "recent": recent_moves[-4:]})
                if not r.get("ok"):
                    _write_state(note=r.get("error") or "落子失败")
                    time.sleep(0.8)
                    continue
                if not r.get("move"):
                    ev(page, END_GAME_JS)
                    recent_moves = []
                    sig_hist = []
                    time.sleep(1.2)
                    continue
                avoid = {"src": r["move"]["src"], "dst": r["move"]["dst"]}
                mv = r["move"]
                step_key = (f"{mv['src']['lIdx']}:{mv['src']['idx']}"
                            f">{mv['dst']['lIdx']}:{mv['dst']['idx']}")
                # 长时间没有新增消除 → 主动结算，避免反复空转
                val = r.get("value")
                if val is not None and last_value >= 0 and val > last_value:
                    no_elim = 0
                    recent_moves = []       # 局面已有进展，解除重复移动限制
                else:
                    no_elim += 1
                    recent_moves.append(step_key)
                    del recent_moves[:-4]
                if val is not None:
                    last_value = val
                # 循环终止条件：同一布局再次出现说明在原地绕圈，直接结算
                sig = r.get("sig")
                if sig and r.get("changed"):
                    sig_hist.append(sig)
                    if sig_hist.count(sig) >= 2:
                        _write_state(note="检测到重复布局，主动结算")
                        ev(page, END_GAME_JS)
                        sig_hist = []
                        recent_moves = []
                        no_elim = 0
                        time.sleep(1.2)
                        continue
                    del sig_hist[:-10]
                if no_elim >= 30:
                    ev(page, END_GAME_JS)
                    no_elim = 0
                    recent_moves = []
                    sig_hist = []
                    time.sleep(1.2)
                    continue
                moves += 1
                _write_state(moves=moves, score=r.get("score") or 0,
                             last={"move": r.get("move"), "tot": r.get("tot"),
                                   "score": r.get("score"), "time": r.get("time"),
                                   "value": r.get("value"),
                                   "changed": r.get("changed"), "sel": r.get("sel")})
                time.sleep(0.35 if r.get("changed") else 0.5)

            _write_state(running=False, phase="已停止", pid=0, games_done=done, moves=moves)
        except Exception as e:
            _write_state(running=False, phase="异常", pid=0, note=str(e)[:300])
            raise
        # 结束后不调用 browser.close()：connect_over_cdp 下它会把自动化 Chrome 一起关掉
        # （下次得重开、重新下 300MB 游戏资源），驱动随 sync_playwright 退出回收


def main() -> None:
    args = sys.argv[1:]
    action = args[0] if args else "status"
    games = 1
    if "--games" in args:
        try:
            games = int(args[args.index("--games") + 1])
        except Exception:
            games = 1
    if action == "start":
        res = start(games)
    elif action == "stop":
        res = stop()
    elif action == "run":
        run(games)
        return
    else:
        res = status()
    print(json.dumps(res, ensure_ascii=False))


if __name__ == "__main__":
    main()
