"""功能模块：我的水滴（自然恢复 + 水桶调度）。

规则：
  * 水滴（道具 7）自然恢复，上限 65（道具配置 reset=[[65]]，约 2 分钟 +1）；
  * 地块浇水每次消耗 1 滴（游戏 `usrLandCtrl.water`，失败提示 `checkItemEnough(7,1)`）；
  * 缺水时先领河边送水人的免费水（每日 11-14、17-21 各 30 滴），再去收地图水桶；
  * 不缺水时，送水人的水只在时段结束前 30 分钟内领取，避免水滴满额溢出浪费；
  * 缺水地块数 > 当前水滴时，收取地图水桶补水：每桶随机 +3~7 滴；
  * 收桶计数命中 `waterwheelCtrl.d.advList` 时游戏会弹 `WaterWheelAdDlg`：
    看广告可领 30 滴（分享 9，每日最多 6 次），程序默认自动看，失败退回普通奖励；
  * 水桶每 30 秒生成 1 个，地图最多 8 个，每日最多收 60 桶；
  * 浇水按整排 4 块（1 滴/块，水滴不足 4 滴时等待），剩余缺口下一轮再补，不阻塞主循环。

每轮把水滴/缺水/水桶状态写入 `water_state.json`，供控制台「我的水滴」卡片展示。
"""

from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path

import core

STATE_FILE = Path(__file__).resolve().parent / "water_state.json"
# 控制台「收取水桶」按钮写这个文件，挂机下一轮读到后立即执行一次手动收桶
REQUEST_FILE = Path(__file__).resolve().parent / "water_collect.request"

WATER_STATE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W && W.G;
  const m = G && G.bucketMgr;
  if (!m || !G.waterwheelCtrl || !G.usrCtrl) return { ok: false, reason: '水桶/水车控制器不可用' };
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const adMod = tray && tray.node ? tray.node.getChildByName('module_WaterWheelAdDlg') : null;
  let cap = 65;
  try {
    const item = W.mo.D.get('c_item', 7);
    const reset = item && item.reset && item.reset[0];
    if (reset && reset[0]) cap = Number(reset[0]) || cap;
  } catch (e) {}
  let shareCnt = 0;
  try {
    const mb = G.shareMgr.getMb(9);
    shareCnt = Number((mb && mb.shareCnt) || 0);
  } catch (e) {}
  return {
    ok: true,
    water: Number(G.usrCtrl.getItemNum(7) || 0),
    cap: cap,
    buckets: Number(m.mapBucketNum || 0),
    bucketMax: Number((m._mCfg && m._mCfg.$bucketExistMax) || 8),
    bucketToday: Number((G.waterwheelCtrl.d && G.waterwheelCtrl.d.count) || 0),
    bucketDayCap: Number((m._mCfg && m._mCfg.$bucketGetMax) || 60),
    bucketNextCd: Number(m._bucketGenCd || 0),
    store: Number(m.storeBucketNum || 0),
    storeMax: Number(m.storeBucketMax || 0),
    pending: Number(m.pendingClicks || 0),
    advList: (G.waterwheelCtrl.d && G.waterwheelCtrl.d.advList) || [],
    adOpen: !!(adMod && adMod.activeInHierarchy),
    shareCnt: shareCnt,
    adLimit: 6
  };
}
"""

# 点击一个地图水桶（等价于玩家点桶）：优先走界面代理，保留游戏自带的建造态/防连点判断
BUCKET_CLICK_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W && W.G;
  const m = G && G.bucketMgr;
  if (!m || !Array.isArray(m.buckets)) return { ok: false, reason: '水桶列表不可用' };
  if (G.buildMgr && G.buildMgr.state !== 0) return { ok: false, reason: '建造模式中' };
  const node = m.buckets.find(n => n && n.isValid && n.activeInHierarchy);
  if (!node) return { ok: false, reason: '没有可点的水桶' };
  const p = (node._components || []).map(c => c._proxy).find(Boolean);
  if (p && p._isClick) return { ok: false, reason: 'busy' };
  if (p && typeof p._tap_grp_touch === 'function') {
    try { p._tap_grp_touch(); return { ok: true, via: 'dlg', left: m.mapBucketNum }; }
    catch (e) { return { ok: false, reason: String(e) }; }
  }
  try { m.onBucketClick(node); return { ok: true, via: 'mgr', left: m.mapBucketNum }; }
  catch (e) { return { ok: false, reason: String(e) }; }
}
"""

AD_CARD_STATE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const mod = tray && tray.node ? tray.node.getChildByName('module_WaterWheelAdDlg') : null;
  if (!mod || !mod.activeInHierarchy) return { open: false };
  const p = (mod._components || []).map(c => c._proxy).find(Boolean);
  return { open: true, recv: !!(p && p._isRecv) };
}
"""

AD_WATCH_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const mod = tray && tray.node ? tray.node.getChildByName('module_WaterWheelAdDlg') : null;
  if (!mod || !mod.activeInHierarchy) return { ok: false, reason: '广告框未打开' };
  const p = (mod._components || []).map(c => c._proxy).find(Boolean);
  if (!p || typeof p._tap_btn_ad !== 'function') return { ok: false, reason: '没有看广告按钮' };
  try { p._tap_btn_ad(); return { ok: true }; } catch (e) { return { ok: false, reason: String(e) }; }
}
"""

AD_NORMAL_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const mod = tray && tray.node ? tray.node.getChildByName('module_WaterWheelAdDlg') : null;
  if (!mod || !mod.activeInHierarchy) return { ok: false, reason: '广告框未打开' };
  const p = (mod._components || []).map(c => c._proxy).find(Boolean);
  if (!p || typeof p._tap_btn_get !== 'function') return { ok: false, reason: '没有领取按钮' };
  try { p._tap_btn_get(); return { ok: true }; } catch (e) { return { ok: false, reason: String(e) }; }
}
"""

# 走协议领完广告奖励后，必须补上弹窗按钮回调里的收尾动作：
# 客户端 _tap_btn_ad 成功回调是 `_isRecv = true; bucketMgr.onBucketClickEnd(); close()`。
# 少了这三步，弹窗会一直挂着、bucketMgr.pendingClicks 永远不清零，后续点桶全部被当成 busy。
AD_DONE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const mod = tray && tray.node ? tray.node.getChildByName('module_WaterWheelAdDlg') : null;
  if (!mod || !mod.activeInHierarchy) return { ok: true, open: false };
  const p = (mod._components || []).map(c => c._proxy).find(Boolean);
  try { if (p) p._isRecv = true; } catch (e) {}
  try { G.bucketMgr && G.bucketMgr.onBucketClickEnd && G.bucketMgr.onBucketClickEnd(); } catch (e) {}
  try {
    if (p && typeof p.close === 'function') p.close();
    else mod.active = false;
  } catch (e) { return { ok: false, reason: String(e) }; }
  return { ok: true, open: !!mod.activeInHierarchy, pending: G.bucketMgr.pendingClicks };
}
"""


def _close_ad_dialog(page) -> dict:
    try:
        return page.evaluate(AD_DONE_JS) or {}
    except Exception as e:
        return {"ok": False, "reason": str(e)}


# 浏览器端没有激励视频：把 loadVideo/playVideo 模拟成功，让分享 9 的领取请求真正发到服务端
AD_SDK_MOCK_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const sdk = G && G.sdk;
  if (!sdk || typeof sdk.run !== 'function') return { ok: false, reason: 'SDK 不可用' };
  if (!W.__sdkRunOrig) W.__sdkRunOrig = sdk.run;
  if (!W.__sdkRunMockFn) {
    W.__sdkRunMockFn = function (name, opt, cb, ctx) {
      if (name === 'loadVideo' || name === 'playVideo') {
        setTimeout(function () { try { cb && cb(null, {}); } catch (e) {} }, 300);
        return;
      }
      return W.__sdkRunOrig.apply(this, arguments);
    };
  }
  if (sdk.run !== W.__sdkRunMockFn) sdk.run = W.__sdkRunMockFn;
  try {
    G.gsStorage.set('adCardCheck', { day: W.mo.DATE.getTime(W.mo.DATE.today()) });
  } catch (e) {}
  return { ok: true };
}
"""

# 河边送水人：每天 11-14、17-21 各可免费领 30 滴（c_gameCfg.$freeWaterTime /
# $freeWaterNum），已领时段记录在 freeWaterCtrl.d.recvIdx。
FREE_WATER_STATE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W && W.G;
  const mo = W && W.mo;
  const c = G && G.freeWaterCtrl;
  if (!c || !c.d) return { ok: false, reason: '送水人控制器不可用' };
  const cfg = mo.D.getMCfg('c_gameCfg') || {};
  const periods = cfg.$freeWaterTime || [];
  const num = cfg.$freeWaterNum || [];
  // recvIdx 是客户端缓存：跨天后如果没有新的服务端推送，里面还是前一天的记录，
  // 直接当成「今天已领」会显示两个时段都已领、也不会再去领。
  // 这里按 uTime/rTime 判断记录是不是今天的，不是今天的就当没领过。
  const ts = (v) => { if (!v) return 0; const t = new Date(v).getTime(); return isNaN(t) ? 0 : t; };
  const d0 = new Date();
  const dayStart = new Date(d0.getFullYear(), d0.getMonth(), d0.getDate()).getTime();
  const fresh = Math.max(ts(c.d.uTime), ts(c.d.rTime)) >= dayStart;
  const recvIdx = fresh ? (c.d.recvIdx || []) : [];
  const now = mo.DATE.date();
  const mk = (h, m) => {
    const base = mo.DATE.thatDay(mo.DATE.date());
    return mo.DATE.addMinutes(mo.DATE.addHours(base, h), m || 0);
  };
  // 距离本时段结束还有多少秒：不缺水时只在快结束时再领，避免水滴满额溢出浪费
  const local = new Date();
  const nowMs = Date.now();
  const endMsOf = (h) => new Date(local.getFullYear(), local.getMonth(), local.getDate(),
                                  Number(h) || 0, 0, 0, 0).getTime();
  const slots = periods.map((p, i) => {
    const start = mk(p[0], 0), end = mk(p[1], 0);
    const claimed = recvIdx.indexOf(i) >= 0;
    const active = !claimed && mo.DATE.isAfter(now, start) && mo.DATE.isBefore(now, end);
    const endInSec = Math.max(0, Math.round((endMsOf(p[1]) - nowMs) / 1000));
    return { idx: i, period: [p[0], p[1]], claimed: claimed, active: active,
             endInSec: endInSec };
  });
  const act = slots.find(s => s.active);
  return {
    ok: true,
    periods: periods,
    recvIdx: recvIdx,
    reward: Number(num[1] || 30),
    iid: Number(num[0] || 7),
    slots: slots,
    activeIdx: act ? act.idx : -1,
    activeEndIn: act ? act.endInSec : -1
  };
}
"""

FREE_WATER_RECV_JS = """
(idx) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const mo = W.mo;
  const c = G.freeWaterCtrl;
  if (!c) return { ok: false, reason: '送水人控制器不可用' };
  W.__freeWater = { done: false, ok: false, err: null };
  try {
    c.recv(idx,
      () => {
        W.__freeWater = { done: true, ok: true, err: null };
        try { mo.emitter.emit('FreeWaterStateRef'); } catch (e) {}
      },
      (e) => {
        W.__freeWater = { done: true, ok: false,
                          err: (e && (e.msg || e.message)) || String(e) };
      });
  } catch (e) {
    return { ok: false, reason: String(e) };
  }
  return { ok: true };
}
"""

FREE_WATER_STATUS_JS = "() => document.getElementById('game-iframe').contentWindow.__freeWater || null"


def _state(page) -> dict:
    return page.evaluate(WATER_STATE_JS) or {}


def read_state(page) -> dict:
    """读取当前水滴/水桶状态，不取水、不写文件。

    供未开启自动收桶时按真实水滴数限制本轮浇水量，避免水滴不足时
    整批浇水请求被服务端整体拒绝。
    """
    return _state(page)


_FREE_TRY_AT: dict[str, float] = {}
# 不缺水时只在时段结束前这么久内领取送水工的水，避免水滴满额溢出浪费
FREE_WATER_LAST_MIN = 30.0


def claim_free_water(page, args=None, urgent: bool = False) -> dict:
    """河边送水人：11-14、17-21 两个时段各可免费领 30 滴。

    urgent=True（有缺水）：进入时段就领，领完再去收水桶；
    urgent=False（不缺水）：只在时段结束前 FREE_WATER_LAST_MIN 分钟内领，
    避免早早领了 30 滴、水滴满额后溢出浪费。
    """
    if args is not None and not getattr(args, "water_free", True):
        return {}
    fs = page.evaluate(FREE_WATER_STATE_JS) or {}
    if not fs.get("ok"):
        return fs
    idx = int(fs.get("activeIdx", -1))
    if idx < 0:
        return fs
    if not urgent:
        try:
            left = float(fs.get("activeEndIn", -1))
        except (TypeError, ValueError):
            left = -1.0
        if left < 0 or left > FREE_WATER_LAST_MIN * 60:
            return fs          # 还没到时段末尾，等快截止时再领
    key = f"{datetime.now():%Y%m%d}:{idx}"
    if time.time() < _FREE_TRY_AT.get(key, 0.0):
        return fs
    _FREE_TRY_AT[key] = time.time() + 300      # 失败后 5 分钟内不重复请求
    period = ""
    for s in fs.get("slots") or []:
        if s.get("idx") == idx:
            p = s.get("period") or []
            if len(p) >= 2:
                period = f"{p[0]}-{p[1]} 点"
            break
    r = page.evaluate(FREE_WATER_RECV_JS, idx) or {}
    if not r.get("ok"):
        core.log(f"送水人：领取失败：{r.get('reason') or '无法触发'}")
        return fs
    end = time.time() + 8.0
    res = {}
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(400)
        res = page.evaluate(FREE_WATER_STATUS_JS) or {}
        if res.get("done"):
            break
    if res.get("done") and res.get("ok"):
        core.log(f"送水人：已领取 {period} 时段 +{fs.get('reward', 30)} 滴")
        return page.evaluate(FREE_WATER_STATE_JS) or fs
    core.log(f"送水人：领取失败：{res.get('err') or '超时'}")
    return fs


def _ad_state(page) -> dict:
    try:
        return page.evaluate(AD_CARD_STATE_JS) or {}
    except Exception:
        return {}


def write_snapshot(page, dry: int = 0, note: str = "") -> dict:
    """把当前水滴/水桶状态写入 water_state.json，供页面展示"""
    st = _state(page)
    if not st.get("ok"):
        return st
    free = page.evaluate(FREE_WATER_STATE_JS) or {}
    data = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "water": st.get("water", 0),
        "cap": st.get("cap", 65),
        "dry": int(dry or 0),
        "buckets": st.get("buckets", 0),
        "bucket_max": st.get("bucketMax", 8),
        "bucket_today": st.get("bucketToday", 0),
        "bucket_day_cap": st.get("bucketDayCap", 60),
        "bucket_next_cd": st.get("bucketNextCd", 0),
        "store": st.get("store", 0),
        "store_max": st.get("storeMax", 0),
        "adv_list": st.get("advList", []),
        "ad_open": bool(st.get("adOpen")),
        "share_cnt": st.get("shareCnt", 0),
        "ad_limit": st.get("adLimit", 6),
        "free_periods": free.get("periods") or [],
        "free_claimed": [bool(s.get("claimed")) for s in (free.get("slots") or [])],
        "free_active": free.get("activeIdx", -1),
        "free_reward": free.get("reward", 30),
        "note": note,
    }
    try:
        tmp = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, STATE_FILE)
    except OSError as e:
        core.log(f"水滴状态写入失败：{e}")
    return data


# 收桶限速：连点水桶最容易被判「第三方工具」，强制 1 秒 1 个
BUCKET_MIN_GAP = 1.0


def _throttle_bucket(page, last_click: float) -> float:
    """点桶前调用：不足 1 秒则补足，返回本次点击时间"""
    gap = BUCKET_MIN_GAP - (time.time() - last_click)
    if gap > 0:
        page.wait_for_timeout(int(gap * 1000))
    return time.time()


def _wait_bucket(page, water_before: int, buckets_before: int, timeout: float = 12.0) -> dict:
    """等一次收桶结算：出现广告框立即返回；否则等 pending 归零且水量/桶数有变化"""
    end = time.time() + timeout
    st = {}
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(400)
        ban = core.check_ban(page)
        if ban:
            # 锁号后 pendingClicks 永远不会结算，继续等只会让游戏自己重试刷新锁定时间
            core.note_ban(ban, "收水桶")
            return _state(page)
        st = _state(page)
        if not st.get("ok"):
            continue
        if st.get("adOpen"):
            return st
        changed = (st.get("water", 0) != water_before
                   or st.get("buckets", 0) != buckets_before)
        if st.get("pending", 0) == 0 and changed:
            return st
    return st or _state(page)


def _keep_ad_bucket(st: dict, args=None) -> bool:
    """下一桶是否会触发「看广告 +30 滴」；按设置留给人工去领，不在 PC 上浪费掉"""
    if args is not None and not getattr(args, "water_keep_ad", True):
        return False
    adv = set()
    for x in st.get("advList") or []:
        try:
            adv.add(int(x))
        except (TypeError, ValueError):
            pass
    if not adv:
        return False
    try:
        today = int(st.get("bucketToday", 0))
    except (TypeError, ValueError):
        today = 0
    try:
        used = int(st.get("shareCnt", 0) or 0)
    except (TypeError, ValueError):
        used = 0
    try:
        limit = int(st.get("adLimit", 0) or 0)
    except (TypeError, ValueError):
        limit = 0
    if limit > 0 and used >= limit:
        return False        # 今日广告次数已用完，不会再弹 30 滴广告
    return (today + 1) in adv


def _handle_ad(page, st: dict, want_ad: bool) -> dict:
    """处理收桶触发的广告框：默认自动看广告领 30 滴，失败退回普通奖励"""
    water_before = int(st.get("water", 0))
    if want_ad:
        # 走「建单 → 广告时长 → 领取」协议：弹窗里那个按钮最终也调 UT.share(9)，
        # 而 UT.share 的内部标记卡死后会永久静默无操作
        ar = core.ad_share(page, 9)
        if ar.get("ok"):
            end = time.time() + 15.0
            while time.time() < end and not core.STOP:
                page.wait_for_timeout(500)
                st2 = _state(page)
                if int(st2.get("water", 0)) > water_before:
                    gain = int(st2.get("water", 0)) - water_before
                    core.log(f"取水：广告奖励 +{gain} 滴（当前 {st2.get('water')}）")
                    _close_ad_dialog(page)      # 补回调：清 pending、关弹窗
                    return _state(page)
            core.log("取水：广告奖励未到账，改领普通奖励")
        else:
            core.log(f"取水：广告领奖未生效（{ar.get('reason') or '未知'}），改领普通奖励")
    r = page.evaluate(AD_NORMAL_JS) or {}
    if not r.get("ok"):
        core.log(f"取水：普通领取失败：{r.get('reason') or '无法触发'}")
        _close_ad_dialog(page)              # 弹窗卡着也要收尾，否则 pending 一直不清零
        return _state(page)
    end = time.time() + 12.0
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(500)
        a = _ad_state(page)
        if not a.get("open"):
            st2 = _state(page)
            gain = int(st2.get("water", 0)) - water_before
            core.log(f"取水：水桶奖励 +{gain} 滴（当前 {st2.get('water')}）")
            return st2
    core.log("取水：普通领取超时")
    _close_ad_dialog(page)
    return _state(page)


def ensure_water(page, dry: int, args=None, dry_total: int | None = None) -> dict:
    """按缺口取水：缺水时先领取送水工的水，再去收水桶，收够本轮浇水即可。

    dry 是本轮实际要浇的块数（整排）；dry_total 是全部缺水块数（含零散不足一排的），
    只用于判断「是否缺水」：缺水就立即领送水工的水，不缺水则等到时段结束前再领。
    """
    dry = max(0, int(dry or 0))
    total_dry = max(0, int(dry_total if dry_total is not None else dry))
    st = _state(page)
    if not st.get("ok"):
        return st
    water = int(st.get("water", 0))
    # 缺水：先领送水工的水；不缺水：只在时段结束前领取（避免水满溢出）
    claim_free_water(page, args, urgent=total_dry > water)
    st = _state(page)
    if not st.get("ok"):
        return st
    water = int(st.get("water", 0))
    need = dry - water
    want_ad = bool(getattr(args, "water_ad", True)) if args is not None else True

    if need <= 0:
        write_snapshot(page, dry)
        return st

    core.log(f"取水：需要 {need} 滴（缺水 {dry} 块，当前水滴 {water}），开始收取水桶…")
    clicks = 0
    last_click = 0.0
    limit_note = ""
    pending_since = 0.0             # pendingClicks 迟迟不归零 = 点击回包丢了
    deadline = time.time() + 300    # 单次收桶总时长上限，避免卡死整轮主循环
    while not core.STOP:
        if time.time() > deadline:
            limit_note = "收桶超时"
            core.log("取水：收桶超过 5 分钟仍未完成，本轮中止（剩余缺口下轮再补）")
            break
        ban = core.check_ban(page)
        if ban:
            core.note_ban(ban, "取水")
            limit_note = "风控停机"
            break
        st = _state(page)
        if not st.get("ok"):
            break
        water = int(st.get("water", 0))
        if water >= dry:
            break
        if st.get("adOpen"):
            st = _handle_ad(page, st, want_ad)
            continue
        if int(st.get("pending", 0)) > 0:
            # 点桶后服务端回包丢了的话 pendingClicks 永远不清零，这里必须限时退出
            if not pending_since:
                pending_since = time.time()
            elif time.time() - pending_since > 20:
                limit_note = "点击回包超时"
                core.log("取水：水桶点击回包超时（pending 停留 20 秒），本轮中止")
                break
            page.wait_for_timeout(500)
            continue
        pending_since = 0.0
        if int(st.get("bucketToday", 0)) >= int(st.get("bucketDayCap", 60)):
            limit_note = "今日收桶已达上限"
            core.log(f"取水：今日已收 {st.get('bucketToday')} 桶，达到每日上限，剩余缺口下轮再补")
            break
        if int(st.get("buckets", 0)) <= 0:
            limit_note = "地图暂无可用水桶"
            core.log(f"取水：地图暂无可用水桶（下一桶约 {st.get('bucketNextCd')} 秒），"
                     f"本轮先按现有水滴浇水，剩余缺口下轮再补")
            break
        if _keep_ad_bucket(st, args):
            limit_note = "下一桶触发30滴广告，留给人工领取"
            core.log(f"取水：下一桶（今日第 {int(st.get('bucketToday', 0)) + 1} 桶）"
                     f"会触发 30 滴广告，按设置留给人工领取，本轮停止收桶")
            break

        water_before = water
        buckets_before = int(st.get("buckets", 0))
        last_click = _throttle_bucket(page, last_click)
        r = page.evaluate(BUCKET_CLICK_JS) or {}
        if not r.get("ok"):
            if r.get("reason") == "busy":
                page.wait_for_timeout(600)
                continue
            limit_note = r.get("reason") or "无法点击水桶"
            core.log(f"取水：{limit_note}")
            break
        clicks += 1
        st = _wait_bucket(page, water_before, buckets_before)
        if st.get("adOpen"):
            continue                  # 下一圈处理广告框
        gain = int(st.get("water", 0)) - water_before
        if gain:
            core.log(f"取水：收取水桶 +{gain} 滴（当前 {st.get('water')}）")
        if int(st.get("buckets", 0)) <= 0 or int(st.get("pending", 0)) > 0:
            page.wait_for_timeout(600)

    st = _state(page)
    if st.get("ok"):
        core.log(f"取水：完成，水滴 {st.get('water')}/{st.get('cap')}，"
                 f"今日收桶 {st.get('bucketToday')}/{st.get('bucketDayCap')}"
                 + (f"（{limit_note}）" if limit_note else ""))
    write_snapshot(page, dry, limit_note)
    return st


def pending_buckets(page) -> dict:
    """日终检查用：地图还有水桶、且今日未达收桶上限时返回当前状态，否则返回 {}"""
    st = _state(page)
    if not st.get("ok"):
        return {}
    if int(st.get("buckets", 0)) <= 0:
        return {}
    if int(st.get("bucketToday", 0)) >= int(st.get("bucketDayCap", 60)):
        return {}
    return st


def take_request() -> bool:
    """控制台点了「收取水桶」：挂机下一轮读取并删除请求文件"""
    try:
        if not REQUEST_FILE.exists():
            return False
        # 超过 10 分钟的旧请求直接丢弃，避免挂机重启后才触发一次莫名其妙的收桶
        if time.time() - REQUEST_FILE.stat().st_mtime > 600:
            REQUEST_FILE.unlink()
            return False
        REQUEST_FILE.unlink()
        return True
    except OSError as e:
        core.log(f"手动收桶：读取请求失败：{e}")
        return False


def collect_buckets(page, args=None) -> dict:
    """手动收桶：不按缺水缺口，收光当前地图水桶；广告框照常自动领 +30 滴。

    开启 water.keep_ad 时，下一桶会触发 30 滴广告则停止收桶，把该桶留给人工领取。
    """
    want_ad = bool(getattr(args, "water_ad", True)) if args is not None else True
    st = _state(page)
    if not st.get("ok"):
        core.log(f"手动收桶：{st.get('reason') or '读取水滴状态失败'}")
        return st
    core.log(f"手动收桶：开始收取地图水桶（当前 {st.get('water')}/{st.get('cap')}，"
             f"地图 {st.get('buckets')} 个）")
    clicks = 0
    last_click = 0.0
    limit_note = ""
    pending_since = 0.0
    deadline = time.time() + 300
    while not core.STOP:
        if time.time() > deadline:
            limit_note = "收桶超时"
            core.log("手动收桶：收桶超过 5 分钟仍未完成，本轮中止")
            break
        ban = core.check_ban(page)
        if ban:
            core.note_ban(ban, "手动收桶")
            limit_note = "风控停机"
            break
        st = _state(page)
        if not st.get("ok"):
            break
        if st.get("adOpen"):
            st = _handle_ad(page, st, want_ad)
            continue
        if int(st.get("pending", 0)) > 0:
            if not pending_since:
                pending_since = time.time()
            elif time.time() - pending_since > 20:
                limit_note = "点击回包超时"
                core.log("手动收桶：水桶点击回包超时（pending 停留 20 秒），本轮中止")
                break
            page.wait_for_timeout(500)
            continue
        pending_since = 0.0
        if int(st.get("bucketToday", 0)) >= int(st.get("bucketDayCap", 60)):
            limit_note = "今日收桶已达上限"
            core.log(f"手动收桶：今日已收 {st.get('bucketToday')} 桶，达到每日上限")
            break
        if int(st.get("buckets", 0)) <= 0:
            limit_note = "地图暂无可用水桶"
            core.log(f"手动收桶：地图暂无可用水桶（下一桶约 {st.get('bucketNextCd')} 秒）")
            break
        if _keep_ad_bucket(st, args):
            limit_note = "下一桶触发30滴广告，留给人工领取"
            core.log(f"手动收桶：下一桶（今日第 {int(st.get('bucketToday', 0)) + 1} 桶）"
                     f"会触发 30 滴广告，按设置留给人工领取，本轮停止")
            break

        water_before = int(st.get("water", 0))
        buckets_before = int(st.get("buckets", 0))
        last_click = _throttle_bucket(page, last_click)
        r = page.evaluate(BUCKET_CLICK_JS) or {}
        if not r.get("ok"):
            if r.get("reason") == "busy":
                page.wait_for_timeout(600)
                continue
            limit_note = r.get("reason") or "无法点击水桶"
            core.log(f"手动收桶：{limit_note}")
            break
        clicks += 1
        st = _wait_bucket(page, water_before, buckets_before)
        if st.get("adOpen"):
            continue
        gain = int(st.get("water", 0)) - water_before
        if gain:
            core.log(f"手动收桶：收取水桶 +{gain} 滴（当前 {st.get('water')}）")
        if int(st.get("buckets", 0)) <= 0 or int(st.get("pending", 0)) > 0:
            page.wait_for_timeout(600)

    st = _state(page)
    if st.get("ok"):
        core.log(f"手动收桶：完成，共收 {clicks} 桶，水滴 {st.get('water')}/{st.get('cap')}，"
                 f"今日收桶 {st.get('bucketToday')}/{st.get('bucketDayCap')}"
                 + (f"（{limit_note}）" if limit_note else ""))
    write_snapshot(page, 0, limit_note)
    return st
