"""功能模块：游戏 → 巧手烹糕（感恩活动 · 回归玩法）

入口链路（全部走游戏内接口/组件方法，不做图像识别）：
    主页「感恩活动」入口（Entrance_1045）→ PActGratitudeScene
    → 「召回」按钮（module_ActGratitudeLayer._tap_btn_recall）
    → 回归活动层 ActBackCommLayer 的「巧手烹糕召回」页签（index 1）
    → module_ActFeastGameBack26UI → 「制作」按钮

小游戏是 4 步节奏判定，成功窗口由 PlayDlg 每帧算好写进 d._isRight：
    第1步 angle ∈ (-20°, 20°)，第2步 angle ∈ (-20°, 20°)，
    第3步 scale ∈ (0.5, 0.6)，第4步 x ∈ (-50, +50)
本模块在页面内用 16ms 轮询 d._isRight，命中就调用 _tap_btn_stepOptN，
避免跨进程往返造成的输入延迟（实测游戏只有 7~8 fps）。

次数与材料：
    - 每次点击「制作」消耗 1 份材料（道具 1788），倍率固定为 1，
      绝不勾选「制作10次/50次」。
    - 控制台「开始制作」写请求文件；挂机下一轮执行，结果写入 feast_state.json。
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import core

ROOT = Path(__file__).resolve().parent
REQUEST_FILE = ROOT / "feast.request"
STATE_FILE = ROOT / "feast_state.json"

MATERIAL_ID = 1788          # 制作材料（每局消耗 1 份，倍率固定 1）
ITEM_NAMES = {1788: "材料", 1789: "花饼", 7: "水滴", 1: "元宝",
              11: "金币", 1001: "加速卡", 1002: "花坊币", 1003: "雇佣书"}

MAX_PER_ROUND = 6           # 单轮最多制作几局，避免长时间占着活动场景
SCENE = "Canvas/root/safeRoot/uiStage/contentSceneShell/PActGratitudeScene"
SHELL = "Canvas/root/safeRoot/uiStage/contentSceneShell"

# 公共 JS 前缀：节点查找 / 组件代理 / 弹窗
_HELPERS = """
  const W = document.getElementById('game-iframe').contentWindow;
  const cc = W && W.cc, G = W && W.G;
  if (!cc || !G) return { ok: false, reason: '游戏未就绪' };
  const scene = cc.director.getScene();
  const find = (nm) => {
    let hit = null;
    const walk = (n, d) => {
      if (!n || d > 20 || hit) return;
      if (n.name === nm) { hit = n; return; }
      (n.children || []).forEach(k => walk(k, d + 1));
    };
    walk(scene, 0);
    return hit;
  };
  const proxyOf = (n) => {
    if (!n) return null;
    const c = (n._components || []).find(x => x._proxy);
    return c ? c._proxy : null;
  };
  const shells = () => {
    const s = cc.find('SHELL_PATH');
    return s ? s.children.filter(n => n.activeInHierarchy).map(n => n.name) : [];
  };
""".replace("SHELL_PATH", SHELL)

CHECK_JS = "() => {" + _HELPERS + """
  const out = { ok: true, shells: shells(),
                home: shells().indexOf('PHomeScene') >= 0,
                scene: !!cc.find('SCENE_PATH') };
  const layer = find('module_ActBackCommLayer');
  const ui = find('module_ActFeastGameBack26UI');
  const play = find('module_ActFeastGameBack26PlayDlg');
  const res = find('module_ActFeastGameBack26ResultDlg');
  out.layer = !!layer;
  out.ui = !!ui;
  out.tab = -1;
  if (layer) { const p = proxyOf(layer); if (p) { try { out.tab = p._idx; } catch (e) {} } }
  if (ui) {
    const p = proxyOf(ui);
    if (p) {
      try { out.rate = p.d._rate; out.mat = p.d._costItemNum; } catch (e) {}
    }
  }
  out.play = !!play;
  out.result = !!res;
  if (play) {
    const p = proxyOf(play);
    if (p) { try { out.status = p.d._status; out.step = p.d._step; out.playRate = p.d.rate; } catch (e) {} }
  }
  if (res) {
    const p = proxyOf(res);
    if (p) { try { out.rwd = p.d.rwdList || []; } catch (e) {} }
  }
  return out;
}
""".replace("SCENE_PATH", SCENE)

OPEN_SCENE_JS = "() => {" + _HELPERS + """
  let entry = null;
  const walk = (n, d) => {
    if (!n || d > 18 || entry) return;
    if (n.name === 'Entrance_1045') { entry = n; return; }
    (n.children || []).forEach(k => walk(k, d + 1));
  };
  walk(scene, 0);
  if (!entry) return { ok: false, reason: '找不到「感恩活动」入口' };
  const p = proxyOf(entry);
  if (!p || !p.d || !p.d.cfg) return { ok: false, reason: '活动入口未就绪' };
  const cfg = p.d.cfg;
  let phase = null;
  try { phase = p.d.actCtrl && p.d.actCtrl.getPhase(0); } catch (e) {}
  if (phase === 4 || phase === 0) return { ok: false, reason: '感恩活动未开放' };
  const jump = G.JumpUT.getJumpData({ layerName: cfg.layerName, dlgName: cfg.dlg, param: cfg.param });
  if (cfg.dlg) { G.uiStack.show(cfg.dlg, { data: jump }); return { ok: true, via: 'dlg' }; }
  if (!cfg.scene) return { ok: false, reason: '活动入口未配置场景' };
  if (cfg.isRun) G.uiStack.open(cfg.scene, { data: jump });
  else G.uiStack.push(cfg.scene, { data: jump });
  return { ok: true, via: 'scene' };
}
"""

OPEN_LAYER_JS = "() => {" + _HELPERS + """
  const layer = find('module_ActBackCommLayer');
  const ui = find('module_ActFeastGameBack26UI');
  if (ui) return { ok: true, action: 'ready' };
  if (!layer) {
    const main = find('module_ActGratitudeLayer');
    const p = proxyOf(main);
    if (!p || typeof p._tap_btn_recall !== 'function') {
      return { ok: false, reason: '活动主界面未就绪' };
    }
    p._tap_btn_recall();
    return { ok: true, action: 'recall' };
  }
  const p = proxyOf(layer);
  if (!p || typeof p._onTabClick !== 'function') return { ok: false, reason: '回归活动层未就绪' };
  try { p._onTabClick(1); } catch (e) { return { ok: false, reason: '切换页签失败: ' + e.message }; }
  return { ok: true, action: 'tab' };
}
"""

FORCE_RATE_JS = "() => {" + _HELPERS + """
  const ui = find('module_ActFeastGameBack26UI');
  const p = proxyOf(ui);
  if (!p) return { ok: false, reason: '巧手烹糕面板未就绪' };
  // 只做单次：把「10 次 / 50 次」两个勾选全部取消
  try {
    if (typeof p._onChange_checked10 === 'function') p._onChange_checked10(false);
  } catch (e) {}
  let defineRate = null;
  try { defineRate = G.ActGratitudeDefine.rate; } catch (e) {}
  let rate = null, mat = null;
  try { rate = p.d._rate; mat = p.d._costItemNum; } catch (e) {}
  return { ok: rate === 1, rate, defineRate, mat };
}
"""

START_JS = "() => {" + _HELPERS + """
  const ui = find('module_ActFeastGameBack26UI');
  const p = proxyOf(ui);
  if (!p) return { ok: false, reason: '巧手烹糕面板未就绪' };
  let rate = null;
  try { rate = p.d._rate; } catch (e) {}
  if (rate !== 1) return { ok: false, reason: '倍率不是 1 次（当前 ' + rate + '）' };
  try { p._tap_btn_game(); } catch (e) { return { ok: false, reason: '打开玩法失败: ' + e.message }; }
  return { ok: true };
}
"""

# 4 步全部在页面内完成：16ms 轮询 _isRight，命中立刻触发对应按钮
PLAY_JS = "async () => {" + _HELPERS + """
  const dlg = find('module_ActFeastGameBack26PlayDlg');
  const p = proxyOf(dlg);
  if (!p) return { ok: false, reason: '玩法弹窗未打开' };
  if (p.d.rate !== 1) return { ok: false, reason: '玩法倍率不是 1' };
  const sleep = (ms) => new Promise(r => setTimeout(r, ms));
  const log = [];
  for (let step = 1; step <= 4; step++) {
    const t0 = Date.now();
    let tapped = false;
    while (Date.now() - t0 < 20000) {
      if (p.d._step !== step) break;
      if (p.d._isRight) {
        try { p['_tap_btn_stepOpt' + step](); } catch (e) { log.push('tapErr:' + e.message); }
        tapped = true;
        break;
      }
      await sleep(16);
    }
    log.push({ step, tapped, status: p.d._status, curStep: p.d._step });
    if (!tapped) return { ok: false, reason: '第 ' + step + ' 步等待窗口超时', log };
    const t1 = Date.now();
    while (Date.now() - t1 < 8000) {
      if (p.d._step > step || p.d._status >= 5) break;
      await sleep(30);
    }
    if (p.d._step <= step && p.d._status < 5) {
      return { ok: false, reason: '第 ' + step + ' 步未推进', log };
    }
  }
  return { ok: true, status: p.d._status, step: p.d._step, log };
}
"""

CLOSE_JS = "() => {" + _HELPERS + """
  const out = { result: false, play: false };
  const res = find('module_ActFeastGameBack26ResultDlg');
  if (res) {
    const p = proxyOf(res);
    if (p && typeof p._tap_btn_close === 'function') {
      try { p._tap_btn_close(); out.result = true; } catch (e) {}
    }
  }
  const gift = find('module_ActGratitudeGiftDlg');
  if (gift) {
    const p = proxyOf(gift);
    if (p && typeof p._tap_btn_close === 'function') {
      try { p._tap_btn_close(); out.gift = true; } catch (e) {}
    }
  }
  const play = find('module_ActFeastGameBack26PlayDlg');
  if (play) {
    const p = proxyOf(play);
    if (p && typeof p._tap_btn_close === 'function') {
      try { p._tap_btn_close(); out.play = true; } catch (e) {}
    }
  }
  return out;
}
"""

EXIT_JS = "async () => {" + _HELPERS + """
  const out = { pops: 0, before: shells() };
  for (let i = 0; i < 5; i++) {
    if (shells().indexOf('PHomeScene') >= 0) break;
    try { G.uiMgr.pop(); } catch (e) { out.err = String(e); break; }
    out.pops++;
    await new Promise(r => setTimeout(r, 2000));
  }
  out.after = shells();
  return out;
}
"""

ITEM_NUM_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W && W.G;
  if (!G) return { ok: false };
  // 活动材料挂在活动控制器的背包里，不是 usrCtrl 的普通道具
  try {
    const a = G.actMgr && G.actMgr.getActByTmpType(5210);
    if (a && typeof a.getBagItem === 'function') {
      return { ok: true, n: Number(a.getBagItem(1788)) || 0 };
    }
  } catch (e) {}
  try { return { ok: true, n: Number(G.usrCtrl.getItemNum(1788)) || 0 }; }
  catch (e) { return { ok: false }; }
}
"""


# --------------------------------------------------------------------------
# 状态与请求文件
# --------------------------------------------------------------------------

def read_state() -> dict:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_state(data: dict) -> None:
    merged = read_state()
    merged.update(data)
    merged["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        core.log(f"巧手烹糕：写状态失败：{e}")


def take_request() -> dict | None:
    """控制台点了「开始制作」：挂机下一轮读取并删除请求文件"""
    try:
        if not REQUEST_FILE.exists():
            return None
        if time.time() - REQUEST_FILE.stat().st_mtime > 900:
            REQUEST_FILE.unlink()
            return None
        data = json.loads(REQUEST_FILE.read_text(encoding="utf-8") or "{}")
        REQUEST_FILE.unlink()
        return data if isinstance(data, dict) else {}
    except Exception as e:
        core.log(f"巧手烹糕：读取请求失败：{e!r}")
        return None


def _reward_text(rwd: list) -> str:
    parts = []
    for it in (rwd or []):
        try:
            iid, cnt = int(it.get("iid") or 0), int(it.get("count") or 0)
        except Exception:
            continue
        if cnt <= 0:
            continue
        parts.append(f"{ITEM_NAMES.get(iid, '道具' + str(iid))}×{cnt}")
    return "、".join(parts) or "无可显示奖励"


def _wait(page, timeout: float, pred, interval: float = 1.0) -> dict:
    end = time.time() + timeout
    st = {}
    while time.time() < end and not core.STOP:
        st = page.evaluate(CHECK_JS) or {}
        if pred(st):
            return st
        page.wait_for_timeout(int(interval * 1000))
    return st


def _prepare(page) -> dict:
    """把游戏带到「巧手烹糕」面板；返回最后一次状态"""
    st = page.evaluate(CHECK_JS) or {}
    if not st.get("ok"):
        return st
    if not st.get("scene"):
        if not st.get("home"):
            return {"ok": False, "transient": True,
                    "reason": "当前不在花园主界面，等下一轮"}
        res = page.evaluate(OPEN_SCENE_JS) or {}
        if not res.get("ok"):
            return {"ok": False, "transient": True, "reason": res.get("reason") or "打开活动失败"}
        st = _wait(page, 45, lambda s: s.get("scene"), 1.2)
        if not st.get("scene"):
            return {"ok": False, "transient": True, "reason": "打开感恩活动超时"}
    if not st.get("ui"):
        deadline = time.time() + 90
        while time.time() < deadline and not core.STOP:
            res = page.evaluate(OPEN_LAYER_JS) or {}
            if not res.get("ok"):
                return {"ok": False, "transient": True,
                        "reason": res.get("reason") or "打开回归活动失败"}
            st = _wait(page, 3, lambda s: s.get("ui"), 1.0)
            if st.get("ui"):
                break
            # 页签 prefab 首次加载较慢，继续重试
            if res.get("action") == "tab" and st.get("layer") and st.get("tab") == 1:
                page.wait_for_timeout(1500)
        if not st.get("ui"):
            return {"ok": False, "transient": True, "reason": "等待巧手烹糕面板超时"}
    return st


def play_once(page, reserve: int = 0) -> dict:
    """准备面板 → 确认单次倍率 → 打一局 → 读奖励并关闭弹窗"""
    st = _prepare(page)
    if not st.get("ok"):
        return {"ok": False, "transient": bool(st.get("transient")),
                "reason": st.get("reason") or "准备面板失败"}

    r = page.evaluate(FORCE_RATE_JS) or {}
    if not r.get("ok"):
        return {"ok": False, "reason": r.get("reason") or "无法切换到单次制作"}
    mat = r.get("mat")
    if mat is None:
        return {"ok": False, "reason": "读不到材料数量"}
    if int(mat) - int(reserve) < 1:
        return {"ok": False, "reason": "material"}

    res = page.evaluate(START_JS) or {}
    if not res.get("ok"):
        return {"ok": False, "reason": res.get("reason") or "无法开始制作"}

    st = _wait(page, 30, lambda s: s.get("play") or s.get("result"), 1.0)
    if not st.get("play"):
        # 材料被别的操作消耗掉时 button 会转到礼包弹窗：再读一次材料确认
        page.wait_for_timeout(1000)
        now = page.evaluate(CHECK_JS) or {}
        mat_now = now.get("mat")
        page.evaluate(CLOSE_JS)
        if mat_now is not None and int(mat_now) - int(reserve) < 1:
            return {"ok": False, "reason": "material"}
        return {"ok": False, "transient": True, "reason": "玩法弹窗未出现（等下一轮）"}
    if st.get("playRate") != 1:
        page.evaluate(CLOSE_JS)
        return {"ok": False, "reason": f"玩法倍率异常（{st.get('playRate')}），已取消"}

    play = page.evaluate(PLAY_JS) or {}
    if not play.get("ok"):
        page.evaluate(CLOSE_JS)
        return {"ok": False, "reason": play.get("reason") or "小游戏失败", "log": play.get("log")}
    core.note_rqst(True)

    st = _wait(page, 75, lambda s: s.get("result"), 1.2)
    if not st.get("result"):
        core.note_rqst(False)
        page.evaluate(CLOSE_JS)
        return {"ok": False, "reason": "等待奖励结算超时", "log": play.get("log")}
    rwd = st.get("rwd") or []
    page.evaluate(CLOSE_JS)
    page.wait_for_timeout(1200)
    # 结果弹窗关闭后再次关闭残留的玩法弹窗，并刷新材料数
    page.evaluate(CLOSE_JS)
    mat_after = None
    after = _wait(page, 6, lambda s: s.get("ui") and not s.get("play"), 0.8)
    if after.get("ui") and after.get("mat") is not None:
        mat_after = int(after["mat"])
    return {"ok": True, "reward": rwd, "reward_text": _reward_text(rwd),
            "material": mat_after if mat_after is not None else max(0, int(mat) - 1)}


def exit_activity(page) -> None:
    """离开活动场景回花园主界面，下一轮种植/订单照常执行"""
    try:
        page.evaluate(EXIT_JS)
    except Exception:
        pass


def _sync_material(page, st: dict) -> None:
    """空闲时也刷新一次材料数量，方便控制台随时看到剩余份数"""
    try:
        info = page.evaluate(ITEM_NUM_JS) or {}
    except Exception:
        return
    if not info.get("ok"):
        return
    n = int(info.get("n") or 0)
    if st.get("material") != n:
        _write_state({"material": n})


def poll(page, times: int, reserve: int) -> int:
    """处理控制台「开始制作」请求 / 继续未完成的会话；返回本轮制作局数"""
    req = take_request()
    st = read_state()
    if req is not None:
        times = int(req.get("times") if req.get("times") is not None else times or 0)
        reserve = int(req.get("reserve") if req.get("reserve") is not None else reserve or 0)
        st = {"active": True, "times": times, "reserve": reserve, "played": 0,
              "wins": 0, "rewards": [], "last_reward": "", "last_reward_at": "",
              "stop_reason": "", "last_error": "",
              "started_at": time.strftime("%Y-%m-%d %H:%M:%S")}
        _write_state(st)
        plan = f"{times} 次" if times > 0 else "材料用完为止"
        core.log(f"巧手烹糕：收到开始请求（{plan}，保留 {reserve} 份材料）")

    if not st.get("active"):
        _sync_material(page, st)
        return 0

    times = int(st.get("times") or 0)
    reserve = int(st.get("reserve") or 0)
    played = int(st.get("played") or 0)
    games = 0
    stop_reason = ""
    while not core.STOP and games < MAX_PER_ROUND:
        core.PROGRESS[0] = time.time()
        if times > 0 and played >= times:
            stop_reason = "done"
            break
        r = play_once(page, reserve)
        if not r.get("ok"):
            reason = r.get("reason") or ""
            if reason == "material":
                stop_reason = "material"
                core.log(f"巧手烹糕：材料不足（保留 {reserve} 份），本次结束")
            elif r.get("transient"):
                # 玩家正在别的界面 / 活动加载慢：本次会话保留，下一轮再试
                fails = int(st.get("fails") or 0) + 1
                st["fails"] = fails
                st["last_error"] = reason
                _write_state(st)
                if fails >= 3:
                    stop_reason = "error"
                    core.log(f"巧手烹糕：连续 {fails} 次无法进入活动（{reason}），本次结束")
                else:
                    core.log(f"巧手烹糕：{reason}，下一轮重试")
            else:
                stop_reason = "error"
                st["last_error"] = reason
                core.log(f"巧手烹糕：{reason}")
            break
        games += 1
        st["fails"] = 0
        played += 1
        rwd = r.get("reward") or []
        rewards = list(st.get("rewards") or [])
        rewards.append({"at": time.strftime("%Y-%m-%d %H:%M:%S"),
                        "items": rwd, "text": r.get("reward_text")})
        st.update({"played": played, "wins": int(st.get("wins") or 0) + 1,
                   "material": r.get("material"), "last_reward": r.get("reward_text"),
                   "last_reward_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                   "rewards": rewards[-50:]})
        _write_state(st)
        left = f"剩 {times - played} 次" if times > 0 else "材料用完为止"
        core.log(f"巧手烹糕：第 {played} 局完成 4/4，获得 {r.get('reward_text')}"
                 f"（{left}，材料 {r.get('material')} 份）")
        core.sleep(1.0)

    exit_activity(page)

    if not stop_reason and not core.STOP:
        stop_reason = ""      # 本轮到上限，会话保持 active，下一轮继续
    if stop_reason:
        _write_state({"active": False, "stop_reason": stop_reason})
        if stop_reason == "done":
            core.log(f"巧手烹糕：计划 {times} 次已完成")
    elif games:
        core.log(f"巧手烹糕：本轮制作 {games} 局，下一轮继续")
    return games
