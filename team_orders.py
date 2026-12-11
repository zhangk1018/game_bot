"""功能模块 6：居民团体单（OrderTeam）。

游戏里的流程：
  1. 收到邀请后点「开始接单」（takeOrder）；订单持续 $orderTeamTime 秒（当前 50 秒）；
  2. 期间什么都不用做，时间到后弹出领奖框；
  3. 点「领取」拿基础奖励（recvRwd）；
  4. 领奖后游戏会问「再来一单」（花金币），这里选择放弃（takeOrder(false, true)）。

本模块优先复用游戏弹窗（开始接单 / 领取 / 放弃），弹窗不在时直接调用
orderTeamCtrl 的接口，保证后台运行时也能完成整套流程。

检查节奏：由主循环驱动，每隔一轮看一次；进行中不发起任何请求，等倒计时结束。
"""

from __future__ import annotations

import time

import core
from resident_orders import (TEAM_DAILY_MAX, note_total_limit, reached_limit_kinds,
                             total_limit, total_limit_reached)

# 团体单控制器状态 + 相关弹窗是否打开
TEAM_STATE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const c = G && G.orderTeamCtrl;
  if (!c || !c.d) return { ok: false, reason: '团体单控制器不可用' };
  const d = c.d;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const open = (n) => {
    const m = tray && tray.node ? tray.node.getChildByName('module_' + n) : null;
    return !!(m && m.activeInHierarchy);
  };
  const start = d.startTime ? new Date(d.startTime).getTime() : 0;
  let dur = 50;
  try { dur = Number(W.mo.D.getMCfg('c_orderTeam').$orderTeamTime) || 50; } catch (e) {}
  const now = Date.now();
  return {
    ok: true,
    status: d.status || 0,
    getStatus: c.getStatus(),
    duration: dur,
    startKey: start ? String(start) : '',
    elapsed: start ? Math.round((now - start) / 1000) : null,
    remain: start ? Math.max(0, Math.round((start + dur * 1000 - now) / 1000)) : null,
    orderNum: d.orderNum || 0,
    flowerId: d.flowerId || 0,
    remainingNum: d.remainingNum || 0,
    activeCnt: d.activeCnt || 0,
    cantBuy: !!d.cantBuy,
    stored: (d.storedOrders || []).length,
    ui: {
      check: open('OrderTeamCheckDlg'),
      team: open('OrderTeamDlg'),
      finish: open('OrderTeamFinishDlg'),
      buy: open('OrderTeamCheckBuyDlg'),
      flower: open('OrderFlowerDlg')
    }
  };
}
"""

# 接单提示已失效（点了接单但服务端没有开单）：关掉提示框，
# 否则它会一直挡在主界面上，公会/顾客单等需要点按钮的模块全都受影响
TEAM_CLOSE_CHECK_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const mod = tray && tray.node ? tray.node.getChildByName('module_OrderTeamCheckDlg') : null;
  if (!mod || !mod.activeInHierarchy) return { ok: true, already: true };
  const p = (mod._components || []).map(x => x._proxy).find(Boolean);
  if (p && typeof p.close === 'function') {
    try { p.close(); return { ok: true, via: 'close' }; } catch (e) {}
  }
  try { G.uiMgr.close('OrderTeamCheckDlg'); return { ok: true, via: 'uimgr' }; } catch (e) {}
  return { ok: false, reason: '无法关闭' };
}
"""

# 关闭接单提示会弹「客人们将在 30:00 后离开」确认框，点「确定」才真正关掉
TEAM_CONFIRM_LEAVE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const mod = tray && tray.node ? tray.node.getChildByName('module_ConfirmDlg_txt') : null;
  if (!mod || !mod.activeInHierarchy) return { ok: false, absent: true };
  const p = (mod._components || []).map(x => x._proxy).find(Boolean);
  if (p && typeof p._tap_btn_confirm === 'function') {
    try { p._tap_btn_confirm(); return { ok: true }; } catch (e) {}
  }
  return { ok: false, reason: '没有确定按钮' };
}
"""

TEAM_ACT_STATUS_JS = "() => document.getElementById('game-iframe').contentWindow.__teamAct || null"

# 开始接单：邀请弹窗在就点按钮（游戏会顺手关框并打开进行中界面），否则直接调接口
TEAM_ACCEPT_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const c = G.orderTeamCtrl;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const mod = tray && tray.node ? tray.node.getChildByName('module_OrderTeamCheckDlg') : null;
  if (mod && mod.activeInHierarchy) {
    const p = (mod._components || []).map(x => x._proxy).find(Boolean);
    if (p && p.d && p.d.isStored) return { ok: false, reason: '当前是暂存订单列表' };
    if (p && typeof p._tap_btn_accept === 'function') {
      try { p._tap_btn_accept(); return { ok: true, via: 'dlg' }; } catch (e) {}
    }
  }
  W.__teamAct = { done: false, ok: false, err: null };
  try {
    c.takeOrder(true, false,
      () => { W.__teamAct = { done: true, ok: true, err: null }; },
      (e) => { W.__teamAct = { done: true, ok: false, err: (e && (e.msg || e.message)) || String(e) }; });
  } catch (e) {
    return { ok: false, reason: String(e) };
  }
  return { ok: true, via: 'ctrl' };
}
"""

# 领奖：领奖框动画结束后点「领取」，没有弹窗时直接调 recvRwd
TEAM_CLAIM_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const c = G.orderTeamCtrl;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const mod = tray && tray.node ? tray.node.getChildByName('module_OrderTeamFinishDlg') : null;
  if (mod && mod.activeInHierarchy) {
    const p = (mod._components || []).map(x => x._proxy).find(Boolean);
    if (p) {
      if (!p._state) return { ok: true, waiting: true, via: 'dlg' };
      try { p._tap_btn_get(); return { ok: true, via: 'dlg' }; } catch (e) {}
    }
  }
  W.__teamAct = { done: false, ok: false, err: null };
  try {
    c.recvRwd(
      () => { W.__teamAct = { done: true, ok: true, err: null }; },
      (e) => { W.__teamAct = { done: true, ok: false, err: (e && (e.msg || e.message)) || String(e) }; });
  } catch (e) {
    return { ok: false, reason: String(e) };
  }
  return { ok: true, via: 'ctrl' };
}
"""

# 放弃「再来一单」：购买框在就点关闭（会自己走 takeOrder(false,true)），否则直接调接口
TEAM_DECLINE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const c = G.orderTeamCtrl;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const mod = tray && tray.node ? tray.node.getChildByName('module_OrderTeamCheckBuyDlg') : null;
  if (mod && mod.activeInHierarchy) {
    const p = (mod._components || []).map(x => x._proxy).find(Boolean);
    if (p && typeof p.close === 'function') {
      try { p.close(); return { ok: true, via: 'dlg' }; } catch (e) {}
    }
  }
  W.__teamAct = { done: false, ok: false, err: null };
  try {
    c.takeOrder(false, true,
      () => { W.__teamAct = { done: true, ok: true, err: null }; },
      (e) => { W.__teamAct = { done: true, ok: false, err: (e && (e.msg || e.message)) || String(e) }; });
  } catch (e) {
    return { ok: false, reason: String(e) };
  }
  return { ok: true, via: 'ctrl' };
}
"""

# 强制关闭团体单残留弹窗：只走原生 close()，不发其它请求。
# 承接「再来一单」的购买框关闭时会顺手把进行中界面一起关掉
TEAM_FORCE_CLEAN_JS = """
(names) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const closed = [];
  if (!tray || !tray.node) return { closed };
  for (const name of names || []) {
    const mod = tray.node.getChildByName('module_' + name);
    if (!mod || !mod.activeInHierarchy) continue;
    const p = (mod._components || []).map(c => c._proxy).find(Boolean);
    if (!p || typeof p.close !== 'function') continue;
    try { p.close(); closed.push(name); } catch (e) {}
  }
  return { closed };
}
"""

# 放弃后会回到居民订单弹窗，关掉它避免挡住主界面
TEAM_CLEAN_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const closed = [];
  if (!tray || !tray.node) return { closed };
  for (const name of ['OrderFlowerDlg']) {
    const mod = tray.node.getChildByName('module_' + name);
    if (!mod || !mod.activeInHierarchy) continue;
    const p = (mod._components || []).map(c => c._proxy).find(Boolean);
    if (p && typeof p.close === 'function') {
      try { p.close(); closed.push(name); continue; } catch (e) {}
    }
    try { G.uiMgr.close(name); closed.push(name); } catch (e) {}
  }
  return { closed };
}
"""

_WAIT_LOGGED: set[str] = set()
_DECLINE_AT = 0.0
_CLAIM_RETRY_AT = 0.0
_ACCEPT_TRY_AT = 0.0
_CLEAN_AT = 0.0
_LIMIT_LOGGED_DAY = ""
_IDLE_LOGGED = False
_ALL_LIMIT_LOGGED_DAY = ""


def _state(page) -> dict:
    return page.evaluate(TEAM_STATE_JS) or {}


def _act_response(page) -> dict:
    return page.evaluate(TEAM_ACT_STATUS_JS) or {}


def _wait_act(page, timeout: float = 8.0) -> dict:
    end = time.time() + timeout
    st = {}
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(400)
        st = _act_response(page)
        if st.get("done"):
            break
    return st


def _clean_flower_dlg(page) -> None:
    res = page.evaluate(TEAM_CLEAN_JS) or {}
    if res.get("closed"):
        core.log(f"团体单：已关闭弹窗 {'、'.join(res['closed'])}")


def _close_stale_check(page) -> None:
    """关掉点了接单却没开单的提示框（带「客人们将离开」确认框）"""
    r = page.evaluate(TEAM_CLOSE_CHECK_JS) or {}
    if r.get("already"):
        return
    if not r.get("ok"):
        core.log(f"团体单：关闭接单提示失败：{r.get('reason') or '未知原因'}")
        return
    page.wait_for_timeout(500)
    c = page.evaluate(TEAM_CONFIRM_LEAVE_JS) or {}
    if c.get("absent"):
        core.log("团体单：已关闭失效的接单提示")
    elif c.get("ok"):
        core.log("团体单：已关闭失效的接单提示（确认离开）")
    else:
        core.log(f"团体单：关闭接单提示未确认：{c.get('reason') or '未找到确定按钮'}")


def _force_close_team_dlgs(page, names: list[str]) -> None:
    """强制关掉残留的团体单弹窗（带 30 秒冷却，避免每轮反复触发）"""
    global _CLEAN_AT
    if time.time() < _CLEAN_AT:
        return
    _CLEAN_AT = time.time() + 30
    r = page.evaluate(TEAM_FORCE_CLEAN_JS, names) or {}
    closed = r.get("closed") or []
    if closed:
        core.log(f"团体单：已关闭残留弹窗 {'、'.join(closed)}")


def _log_daily_limit() -> None:
    """今日接单次数达上限时只提示一次"""
    global _LIMIT_LOGGED_DAY
    day = time.strftime("%Y-%m-%d")
    if _LIMIT_LOGGED_DAY == day:
        return
    _LIMIT_LOGGED_DAY = day
    core.log(f"团体单：今日已接 {TEAM_DAILY_MAX} 单，达上限，暂停至次日 00:00")


def _post_claim(page, st: dict) -> None:
    """领奖后：游戏会问「再来一单」，按要求选择放弃，并确保弹窗真的关掉。

    购买框的 close() 内部是异步的：服务端回包被丢弃（例如和领奖请求挨得太近）
    时回调不会执行，弹窗就会一直挂在主界面上，挡住公会/顾客单等所有点击操作。
    因此这里必须等弹窗真正消失，没消失就强制关掉。
    """
    global _DECLINE_AT
    if _DECLINE_AT and time.time() < _DECLINE_AT:
        # 放弃流程刚跑过（可能请求被丢），弹窗若还挂着就先清掉，别一直挡着主界面
        ui = st.get("ui") or {}
        if ui.get("buy") or ui.get("team"):
            _force_close_team_dlgs(page, ["OrderTeamCheckBuyDlg", "OrderTeamDlg"])
        return
    ui = st.get("ui") or {}
    remaining = int(st.get("remainingNum") or 0)
    if remaining <= 0 or st.get("cantBuy"):
        # 购买框通常会在领奖框关闭后延迟弹出，稍等一下再统一清理
        page.wait_for_timeout(1500)
        ui = _state(page).get("ui") or {}
        if ui.get("buy") or ui.get("team"):
            _force_close_team_dlgs(page, ["OrderTeamCheckBuyDlg", "OrderTeamDlg"])
        return
    # 领奖与放弃挨得太近时服务端会丢请求，稍等再发
    page.wait_for_timeout(1200)
    r = page.evaluate(TEAM_DECLINE_JS) or {}
    if not r.get("ok"):
        core.log(f"团体单：放弃「再来一单」失败：{r.get('reason') or '无法触发'}")
        _DECLINE_AT = time.time() + 300
        return
    if r.get("via") == "ctrl":
        res = _wait_act(page, 6.0)
        if not res.get("ok"):
            core.log(f"团体单：放弃「再来一单」失败：{res.get('err') or '超时'}")
            _DECLINE_AT = time.time() + 300
            return
    # 等弹窗连续 3 次检测都消失才算真的关掉（购买框可能在放弃回调之后才弹出来）
    absent = 0
    end = time.time() + 7
    while time.time() < end and not core.STOP and absent < 3:
        page.wait_for_timeout(600)
        ui2 = _state(page).get("ui") or {}
        absent = 0 if (ui2.get("buy") or ui2.get("team")) else absent + 1
    if absent < 3:
        core.log("团体单：放弃「再来一单」后弹窗仍未关闭，强制清理")
        _force_close_team_dlgs(page, ["OrderTeamCheckBuyDlg", "OrderTeamDlg", "OrderTeamFinishDlg"])
    _DECLINE_AT = time.time() + 60
    core.log("团体单：已放弃「再来一单」")
    page.wait_for_timeout(800)      # 放弃回调里会重新打开居民订单弹窗，等它出来再关
    _clean_flower_dlg(page)


def _do_claim(page, st: dict) -> int:
    """领奖：优先点领奖框，后台无界面时直接调 recvRwd；返回 1 表示已领取"""
    global _CLAIM_RETRY_AT
    r = page.evaluate(TEAM_CLAIM_JS) or {}
    if r.get("waiting"):
        return 0
    if not r.get("ok"):
        core.log(f"团体单：领奖失败：{r.get('reason') or '无法触发'}")
        _CLAIM_RETRY_AT = time.time() + 30
        return 0
    if r.get("via") == "dlg":
        # 点按钮后游戏的 recvRwd 回调是异步的，等领奖框关掉再判定成功
        end = time.time() + 8
        st2 = _state(page)
        while time.time() < end and not core.STOP:
            st2 = _state(page)
            if not (st2.get("ui") or {}).get("finish"):
                break
            page.wait_for_timeout(600)
        if (st2.get("ui") or {}).get("finish"):
            core.log("团体单：领奖未完成，下轮再试")
            return 0
    else:
        res = _wait_act(page, 8.0)
        if not res.get("ok"):
            err = res.get("err") or "超时"
            if "已领" in err or "已经领" in err:
                core.log("团体单：奖励此前已领取")
            else:
                core.log(f"团体单：领奖失败：{err}")
                _CLAIM_RETRY_AT = time.time() + 30
                return 0
        st2 = _state(page)
    core.log(f"团体单：已领取奖励（第 {st.get('orderNum') or 1} 单）")
    _post_claim(page, st2)
    return 1


def do_team(page, args) -> int:
    """处理居民团体单：开始接单 → 等待到期 → 领取奖励 → 放弃再来一单"""
    global _CLAIM_RETRY_AT, _ACCEPT_TRY_AT, _IDLE_LOGGED
    if getattr(args, "dry_run", False):
        return 0
    st = _state(page)
    if not st.get("ok"):
        return 0

    ui = st.get("ui") or {}
    get_status = int(st.get("getStatus") or 0)
    status = int(st.get("status") or 0)
    dur = int(st.get("duration") or 50)

    # 1) 领奖框已弹出：动画结束后领取
    if ui.get("finish"):
        return _do_claim(page, st)

    # 2) 购买「再来一单」弹窗：直接放弃
    if ui.get("buy"):
        _post_claim(page, st)
        return 0

    # 3) 进行中：什么都不做，等倒计时结束
    if status == 2 or ui.get("team"):
        # 控制器已经没有任何进行中的订单、界面却还挂着：领奖/放弃后没关干净的残留
        if status != 2 and get_status not in (2, 3):
            _force_close_team_dlgs(page, ["OrderTeamCheckBuyDlg", "OrderTeamDlg"])
            return 0
        remain = st.get("remain")
        if get_status == 3 or (remain is not None and remain <= 0):
            # 有进行中界面时它自己会弹领奖框，等下一轮处理，避免重复请求
            if ui.get("team"):
                elapsed = st.get("elapsed")
                # 计时器异常、到期 10 秒还没弹领奖框：直接调接口兜底
                if elapsed is not None and elapsed >= dur + 10 \
                        and time.time() >= _CLAIM_RETRY_AT:
                    return _do_claim(page, st)
                return 0
            if time.time() < _CLAIM_RETRY_AT:
                return 0
            return _do_claim(page, st)
        key = st.get("startKey") or str(st.get("orderNum"))
        if key not in _WAIT_LOGGED:
            _WAIT_LOGGED.add(key)
            core.log(f"团体单：已开始接单，等待 {dur} 秒到期（期间不做任何操作）")
        return 0

    # 4) 已到期但界面没弹（例如后台运行时）：直接领奖
    if get_status == 3:
        if time.time() < _CLAIM_RETRY_AT:
            return 0
        return _do_claim(page, st)

    # 5) 有接单提示（也可能是上一轮遗留、服务器已无订单的提示框）：点「开始接单」
    if status == 1 or (ui.get("check") and status == 0):
        # 页面「订单上限」：今日居民单合计已达上限，不再接新单
        if total_limit_reached(args):
            note_total_limit(total_limit(args))
            if ui.get("check"):
                _close_stale_check(page)
            return 0
        # 今日接单次数已达上限（服务端 activeCnt 累计）：不再接新单，只保留领奖流程
        if int(st.get("activeCnt") or 0) >= TEAM_DAILY_MAX:
            _log_daily_limit()
            if ui.get("check"):
                _close_stale_check(page)     # 达上限还收到邀请：直接关掉，别挡主界面
            return 0
        if time.time() < _ACCEPT_TRY_AT:
            return 0
        _ACCEPT_TRY_AT = time.time() + 60
        r = page.evaluate(TEAM_ACCEPT_JS) or {}
        if not r.get("ok"):
            if "暂存订单列表" not in (r.get("reason") or ""):
                core.log(f"团体单：开始接单失败：{r.get('reason') or '无法触发'}")
            return 0
        if r.get("via") == "dlg":
            page.wait_for_timeout(2000)
            st2 = _state(page)
            if st2.get("status") != 2:
                if status == 1:
                    core.log("团体单：点击「开始接单」后状态未变化，下轮重试")
                else:
                    # 服务器已经没有这单了：必须把提示框关掉，否则它一直挡着主界面
                    _close_stale_check(page)
                return 0
            core.log(f"团体单：已开始接单（第 {st2.get('orderNum') or 1} 单），"
                     f"等待 {dur} 秒到期（期间不做任何操作）")
            _WAIT_LOGGED.add(st2.get("startKey") or str(st2.get("orderNum")))
            return 1
        res = _wait_act(page, 8.0)
        if not res.get("ok"):
            core.log(f"团体单：开始接单失败：{res.get('err') or '超时'}")
            return 0
        st2 = _state(page)
        core.log(f"团体单：已开始接单（第 {st2.get('orderNum') or 1} 单），"
                 f"等待 {dur} 秒到期（期间不做任何操作）")
        _WAIT_LOGGED.add(st2.get("startKey") or str(st2.get("orderNum")))
        return 1

    if int(st.get("activeCnt") or 0) >= TEAM_DAILY_MAX:
        # 团体单已做满每日 2 单：按实际完成数判断其它居民单是否也达上限，避免误报
        global _ALL_LIMIT_LOGGED_DAY
        day = time.strftime("%Y-%m-%d")
        if _ALL_LIMIT_LOGGED_DAY != day:
            _ALL_LIMIT_LOGGED_DAY = day
            reached = set(reached_limit_kinds(args))
            if {"satin", "decorate"} <= reached:
                core.log("居民单：绸缎单、建材单和团体单今日次数均已达上限，"
                         "暂停这三类至次日 00:00")
            else:
                core.log(f"团体单：今日已完成 {TEAM_DAILY_MAX} 单，达上限，"
                         "暂停团体单至次日 00:00")
    elif not _IDLE_LOGGED:
        _IDLE_LOGGED = True
        core.log("团体单：当前没有可接订单，等待服务器邀请")
    return 0
