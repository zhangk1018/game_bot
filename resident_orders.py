"""功能模块 5：居民订单（绸缎单 / 建材单 / 普通居民单）。

对应游戏里的 orderFlowerCtrl：
  * orderSatin：绸缎订单
  * orderDecorate：建材订单
  * orderMap：普通居民单（6 个格位，键 1-6）
直接调用控制器接口交付，不依赖弹窗 UI：
  * 绸缎单 finishSatinOrder / 建材单 finishDecorateOrder
  * 普通居民单 finishOrder(boxId)
订单带 isVideo=1 表示该单被广告锁住：程序不再尝试任何广告解锁，直接按规则跳过
  * 绸缎单 / 建材单 → 只暂停该类型（控制台「订单类型」里取消对应勾选），其它类型继续
  * 普通居民单     → 只跳过该位置，其它位置继续交付
  * 普通居民单位置全部都要广告 → 整类暂停（同样取消对应勾选）
人工看完广告后，下一轮检测到订单不再需要广告即自动恢复。

检查节奏：固定约 1 分钟一次。
"""

from __future__ import annotations

import json
import os
import random
import time
from datetime import datetime, timedelta
from pathlib import Path

import core

# 广告加成剩余时间快照，供控制台展示
BONUS_STATE_FILE = Path(__file__).resolve().parent / "resident_bonus_state.json"
# 今日各类型完成数量快照（普通/绸缎/建材/团体），供控制台「居民订单」卡片展示
COUNTS_STATE_FILE = Path(__file__).resolve().parent / "resident_state.json"

RESIDENT_STATE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const c = G && G.orderFlowerCtrl;
  if (!c || !c.d) return { ok: false, reason: '居民订单控制器不可用' };
  const d = c.d;
  const now = Date.now();
  const bag = (fid) => { try { return G.usrCtrl.getItemNum(fid) || 0; } catch (e) { return 0; } };
  const parse = (items) => (items || []).map(x => ({ id: x[0], need: x[1], have: bag(x[0]) }));
  const cdOf = (v) => {
    if (!v) return 0;
    try { return v.getTime ? v.getTime() : new Date(v).getTime(); } catch (e) { return 0; }
  };
  const pack = (o) => {
    const flowers = parse(o && o.flowers);
    const cd = cdOf(o && o.cdTime);
    return {
      npcId: (o && o.npcId) || 0,
      flowers,
      isVideo: !!(o && o.isVideo),
      cdTime: cd,
      ready: !cd || cd <= now,
      enough: flowers.every(f => f.have >= f.need)
    };
  };
  const normal = [];
  const om = d.orderMap || {};
  Object.keys(om).forEach(k => {
    const o = om[k];
    if (!o) return;
    const item = pack(o);
    item.boxId = Number(k);       // finishOrder(boxId) 用的就是 orderMap 的键
    item.placeIdx = o.placeIdx;
    normal.push(item);
  });
  return { ok: true, satin: pack(d.orderSatin), decorate: pack(d.orderDecorate), normal };
}
"""

RESIDENT_SPECIAL_JS = """
(kind) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const c = W.G.orderFlowerCtrl;
  W.__resident = { done: false, ok: false, err: null };
  const errText = (e) => {
    if (!e) return '未知错误';
    if (typeof e === 'string') return e;
    if (e.msg) return String(e.msg);
    if (e.code !== undefined) return 'code=' + e.code + ' param=' + JSON.stringify(e.param || null).slice(0, 80);
    try { return JSON.stringify(e).slice(0, 120); } catch (_) { return String(e); }
  };
  const ok = () => { W.__resident.done = true; W.__resident.ok = true; };
  const bad = (e) => { W.__resident.done = true; W.__resident.err = errText(e); };
  if (kind === 'satin') c.finishSatinOrder(ok, bad);
  else c.finishDecorateOrder(ok, bad);
  return { ok: true };
}
"""

RESIDENT_STATUS_JS = "() => document.getElementById('game-iframe').contentWindow.__resident || null"

# 普通居民单：orderFlowerCtrl.finishOrder(boxId, ok, bad)，boxId 为 orderMap 的键
RESIDENT_ORDER_JS = """
(boxId) => {
  const W = document.getElementById('game-iframe').contentWindow;
  const c = W.G.orderFlowerCtrl;
  W.__resident = { done: false, ok: false, err: null };
  const errText = (e) => {
    if (!e) return '未知错误';
    if (typeof e === 'string') return e;
    if (e.msg) return String(e.msg);
    if (e.code !== undefined) return 'code=' + e.code + ' param=' + JSON.stringify(e.param || null).slice(0, 80);
    try { return JSON.stringify(e).slice(0, 120); } catch (_) { return String(e); }
  };
  if (typeof c.finishOrder !== 'function') return { ok: false, reason: 'finishOrder 接口不存在' };
  c.finishOrder(
    Number(boxId),
    () => { W.__resident.done = true; W.__resident.ok = true; },
    (e) => { W.__resident.done = true; W.__resident.err = errText(e); }
  );
  return { ok: true };
}
"""

# 广告卡提示（AdCardCheckDlg）：点「继续观看」，让原始 share 流程继续
AD_CARD_CONTINUE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  const mod = tray && tray.node ? tray.node.getChildByName('module_AdCardCheckDlg') : null;
  if (!mod || !mod.activeInHierarchy) return { found: false, clicked: false };
  const p = (mod._components || []).map(c => c._proxy).find(Boolean);
  if (p && typeof p._tap_btn_ad === 'function') {
    try { p._tap_btn_ad(); return { found: true, clicked: true }; } catch (e) {}
  }
  return { found: true, clicked: false };
}
"""

# 浏览器/PC 端没有可用的激励视频：SDK 的 loadVideo 永远不回调，订单会一直卡在
# 「需看广告」。这里把 loadVideo/playVideo 模拟成播放成功，游戏随后会自己调用
# 服务端分享领取接口（tag=sharingOrderSatins / sharingOrderDecorate /
# sharingOrder<槽位>），由服务端直接把订单完成。同时标记「免广告卡」提示今天已
# 展示过，避免每日一次的购买弹窗打断解锁流程。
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
  // 页面/调试脚本可能把 sdk.run 还原过，这里每次都确保挂上模拟实现
  if (sdk.run !== W.__sdkRunMockFn) sdk.run = W.__sdkRunMockFn;
  try {
    G.gsStorage.set('adCardCheck', { day: W.mo.DATE.getTime(W.mo.DATE.today()) });
  } catch (e) {}
  return { ok: true };
}
"""

# 居民订单 → 加成 → 看广告免费获得 4 小时双倍金币：读 videoDoubleCtrl.d.eTime
BONUS_STATE_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const c = W.G && W.G.videoDoubleCtrl;
  if (!c || !c.d) return { ok: false, reason: 'videoDoubleCtrl 不可用' };
  const e = c.d.eTime;
  let end = 0;
  if (e && typeof e.getTime === 'function') end = e.getTime();
  else if (typeof e === 'number') end = e;
  else if (typeof e === 'string') end = new Date(e).getTime() || 0;
  const now = Date.now();
  let exist = null;
  try { exist = c.isExist(); } catch (err) {}
  let canAd = null;
  try { canAd = W.G.UT.isCanAd(11); } catch (err) {}
  return { ok: true, active: exist !== false && end > now, canAd,
           remainSec: Math.max(0, Math.round((end - now) / 1000)), endTime: end };
}
"""

# 居民订单相关弹窗：交付后统一关掉，避免遮住主界面
RESIDENT_DLG_CLEAN_JS = """
() => {
  const W = document.getElementById('game-iframe').contentWindow;
  const G = W.G;
  const tray = G.uiMgr && G.uiMgr.curScene && G.uiMgr.curScene.getTray('dlg');
  if (!tray || !tray.node) return { closed: [] };
  const names = ['OrderFlowerDlg', 'AdCardCheckDlg', 'OrderCustomerFinishDlg', 'AdditionDlg'];
  const closed = [];
  for (const name of names) {
    const mod = tray.node.getChildByName('module_' + name);
    if (!mod || !mod.activeInHierarchy) continue;
    const p = (mod._components || []).map(c => c._proxy).find(Boolean);
    let ok = false;
    if (p && typeof p.close === 'function') {
      try { p.close(); ok = true; } catch (e) {}
    }
    if (!ok) {
      try { G.uiMgr.close(name); ok = true; } catch (e) {}
    }
    if (ok) closed.push(name);
  }
  return { closed };
}
"""

# 检查间隔：需看广告的订单现在会自动解锁，不再放慢检查
_INTERVAL_NORMAL = 60.0
_next_at = 0.0

# 特殊订单失败后（如「操作频繁」）先冷处理 5 分钟，避免每轮重复请求
_SPECIAL_RETRY: dict[str, float] = {}
# 需看广告的订单只提示一次，避免每轮刷屏
_AD_SKIP_LOGGED: set[str] = set()
# 三类居民单各自的每日上限：key -> 次日零点时间戳，0 表示还没到上限
# 只有所有启用的类型都达到上限时，整个居民单模块才暂停到次日 00:00
_KIND_LABEL = {"satin": "绸缎单", "decorate": "建材单", "normal": "普通居民单"}
_DEFAULT_TYPES = ["satin", "decorate", "normal"]
_LIMIT_UNTIL: dict[str, float] = {}


def _next_midnight_ts() -> float:
    return (datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
            + timedelta(days=1)).timestamp()


def _skip_ad(key: str, label: str) -> None:
    if key in _AD_SKIP_LOGGED:
        return
    _AD_SKIP_LOGGED.add(key)
    core.log(f"  {label} 跳过：需看广告")


# 某一类居民单遇到需看广告的单：只暂停这一类，其它类型照常
_TYPE_STOP: dict[str, float] = {}
TYPE_STOP_SEC = 1800.0
# 广告加成无效时普通居民单暂停，只在状态变化时提示一次
_BONUS_OFF_LOGGED = False


def _write_stopped_snapshot() -> None:
    """把「因需看广告而暂停的类型」写入 resident_state.json，供控制台取消对应勾选"""
    try:
        data = json.loads(COUNTS_STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    now = time.time()
    data["stopped"] = {k: int(v) for k, v in _TYPE_STOP.items() if v > now}
    try:
        tmp = COUNTS_STATE_FILE.with_name(COUNTS_STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, COUNTS_STATE_FILE)
    except OSError as e:
        core.log(f"居民单：写广告暂停状态失败：{e}")


def _stop_type(key: str, label: str) -> None:
    """该类居民单遇到需看广告的单：只暂停这一类，不自动看广告"""
    now = time.time()
    if now >= _TYPE_STOP.get(key, 0.0):
        core.log(f"  {label} 需看广告：按配置不自动看广告，只暂停{label}"
                 f"（其它类型继续），控制台已取消该类勾选", mod="居民订单")
    _TYPE_STOP[key] = now + TYPE_STOP_SEC
    _write_stopped_snapshot()


def _resume_type(key: str) -> None:
    """订单已不再需要广告（人工看过）：解除该类型的暂停"""
    if _TYPE_STOP.pop(key, 0.0):
        core.log(f"居民单：{_KIND_LABEL.get(key, key)}不再需要广告，恢复处理",
                 mod="居民订单")
        _write_stopped_snapshot()


def _type_stopped(key: str) -> bool:
    return time.time() < _TYPE_STOP.get(key, 0.0)


def read_bonus(page) -> dict:
    """只读广告加成：供顾客订单/居民单判断是否暂停，不看广告"""
    st = page.evaluate(BONUS_STATE_JS) or {}
    if not st.get("ok"):
        st = dict(st)
        st["reason"] = st.get("reason") or "加成状态不可用"
    return st


def write_bonus_snapshot(page) -> dict:
    """把广告加成剩余时间写入 resident_bonus_state.json，供控制台展示"""
    st = page.evaluate(BONUS_STATE_JS) or {}
    data = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ok": bool(st.get("ok")),
        "active": bool(st.get("active")),
        "remainSec": int(st.get("remainSec") or 0),
        "endTime": int(st.get("endTime") or 0),
        "canAd": st.get("canAd"),
    }
    try:
        tmp = BONUS_STATE_FILE.with_name(BONUS_STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, BONUS_STATE_FILE)
    except OSError as e:
        core.log(f"广告加成状态写入失败：{e}")
    return data


# 今日各类型完成数量：优先取营业报告（statisticsMgr）的当日数据，读不到时退回
# orderFlowerCtrl.tdyFinishOrderMap（1-6 普通、7 绸缎、8 建材）；团体单用 activeCnt。
# 同时读取绸缎/建材的每日上限（c_orderFlower.$dailyMax2 / $dailyMax3）
TDY_FINISH_JS = """
() => {
  try {
    const W = document.getElementById('game-iframe').contentWindow;
    const G = W.G;
    let normal = 0, satin = 0, decorate = 0;
    // 优先用营业报告（statisticsMgr）的当日数据，包含所有渠道完成的订单
    let fromReport = false;
    try {
      const mgr = G.statisticsMgr;
      if (mgr && mgr.mbMap) {
        const d0 = new Date(); d0.setHours(0, 0, 0, 0);
        const mb = mgr.mbMap[String(d0.getTime())];
        const d = mb && mb.$$data;
        if (d) {
          normal = Number(d.orderFlowerFinishNum || 0);
          satin = Number(d.orderSatinFinishNum || 0);
          decorate = Number(d.orderDecorateFinishNum || 0);
          fromReport = true;
        }
      }
    } catch (e) {}
    if (!fromReport) {
      const d = G.orderFlowerCtrl && G.orderFlowerCtrl.d;
      const m = (d && d.tdyFinishOrderMap) || {};
      const v = (k) => Number(m[k] || m[String(k)] || 0);
      normal = 0;
      for (let i = 1; i <= 6; i++) normal += v(i);
      satin = v(7);
      decorate = v(8);
    }
    let cfg = {};
    try { cfg = W.mo.D.getMCfg('c_orderFlower') || {}; } catch (e) {}
    const t = G.orderTeamCtrl && G.orderTeamCtrl.d;
    return {
      ok: true,
      normal: normal,
      satin: satin,
      decorate: decorate,
      team: t ? Number(t.activeCnt || 0) : 0,
      satinLimit: Number(cfg.$dailyMax2) || 120,
      decorateLimit: Number(cfg.$dailyMax3) || 120
    };
  } catch (e) { return { ok: false }; }
}
"""

# 居民团体单每日上限 2 次（服务端在 orderTeamCtrl.d.activeCnt 里累计当天次数）
TEAM_DAILY_MAX = 2
# 最近一次读到的今日完成数（主循环每轮刷新，居民订单模块直接复用）
_COUNTS: dict = {}


def today_finished(page) -> dict:
    """今日已完成的居民单数量（普通 / 绸缎 / 建材 / 团体），读不到时返回空字典"""
    try:
        st = page.evaluate(TDY_FINISH_JS) or {}
    except Exception:
        return {}
    return st if st.get("ok") else {}


def write_counts_snapshot(page, args=None) -> dict:
    """每轮把各类型今日完成数与上限写入 resident_state.json，供控制台展示"""
    global _COUNTS
    st = today_finished(page)
    if not st:
        return {}
    counts = {
        "normal": int(st.get("normal") or 0),
        "satin": int(st.get("satin") or 0),
        "decorate": int(st.get("decorate") or 0),
        "team": int(st.get("team") or 0),
    }
    limits = {
        "satin": int(st.get("satinLimit") or 120),
        "decorate": int(st.get("decorateLimit") or 120),
        "team": TEAM_DAILY_MAX,
    }
    data = {
        "date": time.strftime("%Y-%m-%d"),
        "counts": counts,
        "limits": limits,
        "paused": _day_paused(args, {"counts": counts, "limits": limits}),
        # 因需看广告而暂停的类型（key → 恢复时间戳），控制台据此取消对应勾选
        "stopped": {k: int(v) for k, v in _TYPE_STOP.items() if v > time.time()},
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _COUNTS = data
    try:
        tmp = COUNTS_STATE_FILE.with_name(COUNTS_STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, COUNTS_STATE_FILE)
    except OSError as e:
        core.log(f"居民单：写完成数快照失败：{e}")
    return data


def last_counts() -> dict:
    """最近一次读到的今日完成数快照（主循环每轮刷新）"""
    return dict(_COUNTS)


_TOTAL_LIMIT_LOGGED_DAY = ""


def daily_total(counts: dict | None = None) -> int:
    """今日居民单（普通/绸缎/建材/团体）合计完成数"""
    c = (counts if counts is not None else last_counts()).get("counts") or {}
    return sum(int(c.get(k) or 0) for k in ("normal", "satin", "decorate", "team"))


def total_limit(args) -> int:
    """页面「订单上限」：居民单每日合计最多处理多少单"""
    return max(0, int(getattr(args, "resident_order_max", 0) or 0))


def total_limit_reached(args, counts: dict | None = None) -> bool:
    limit = total_limit(args)
    return bool(limit) and daily_total(counts) >= limit


def note_total_limit(limit: int) -> None:
    """达到每日合计上限时只提示一次"""
    global _TOTAL_LIMIT_LOGGED_DAY
    day = time.strftime("%Y-%m-%d")
    if _TOTAL_LIMIT_LOGGED_DAY == day:
        return
    _TOTAL_LIMIT_LOGGED_DAY = day
    core.log(f"居民单：今日已完成 {daily_total()} 单，达到上限 {limit}，暂停至次日 00:00")


def _day_paused(args, data: dict) -> bool:
    """居民单是否已达到当日全部上限。

    控制台据此把「居民订单」开关显示为关闭，次日零点自动恢复。
    这里按完成数快照判定（而非内存里的 _LIMIT_UNTIL），程序重启后也能正确显示。
    """
    if not args:
        return False
    if total_limit_reached(args, data):
        return True
    enabled = _enabled_types(args)
    if not enabled:
        return False
    counts = data.get("counts") or {}
    limits = data.get("limits") or {}
    for key in enabled:
        limit = int(limits.get(key) or 0)
        # 普通居民单没有游戏内每日上限，只能被页面「订单上限」限制
        if limit <= 0 or int(counts.get(key) or 0) < limit:
            return False
    # 居民团体单属于居民订单的一种：启用时也需要做满才算整体暂停
    if "team" in (getattr(args, "resident_types", None) or []):
        if int(counts.get("team") or 0) < int(limits.get("team") or TEAM_DAILY_MAX):
            return False
    return True


def reached_limit_kinds(args, counts: dict | None = None) -> list[str]:
    """按最近完成数快照，返回已启用且已达到每日上限的居民单类型。

    普通居民单没有游戏内每日上限，只能受页面「订单上限」约束，因此不参与判断。
    """
    data = counts if counts is not None else last_counts()
    c = data.get("counts") or {}
    lim = data.get("limits") or {}
    enabled = list(_enabled_types(args))
    # 团体单不在 _KIND_LABEL 中，需要单独补上
    if "team" in (getattr(args, "resident_types", None) or []):
        enabled.append("team")
    out = []
    for key in enabled:
        if key == "normal":
            continue
        limit = int(lim.get(key) or 0)
        if key == "team" and limit <= 0:
            limit = TEAM_DAILY_MAX
        if limit > 0 and int(c.get(key) or 0) >= limit:
            out.append(key)
    return out


def resident_wait(page, timeout: float = 6.0) -> dict:
    end = time.time() + timeout
    st = {}
    while time.time() < end and not core.STOP:
        page.wait_for_timeout(300)
        st = page.evaluate(RESIDENT_STATUS_JS) or {}
        if st.get("done"):
            break
    return st


def _brief(flowers: list[dict]) -> str:
    return "，".join(f"{f['id']}×{f['need']}(有{f['have']})" for f in flowers)


def _state_text(o: dict) -> str:
    if o.get("isVideo"):
        return "需看广告（跳过）"
    if not o["ready"]:
        return "冷却中"
    if not o["enough"]:
        return "花材不足"
    return "可交付"


def _enabled_types(args) -> list:
    """从配置/命令行取出启用的订单类型，保持 绸缎→建材→普通 的稳定顺序"""
    raw = getattr(args, "resident_types", None)
    if raw is None:
        raw = _DEFAULT_TYPES
    if isinstance(raw, str):
        raw = [x.strip() for x in raw.split(",") if x.strip()]
    return [k for k in _KIND_LABEL if k in (raw or [])]


def _note_limit(key: str, kind: str, enabled: list) -> None:
    """某一类到达每日上限后，提示整体/局部暂停情况"""
    limited = [k for k in enabled if _LIMIT_UNTIL.get(k, 0.0) > time.time()]
    if len(limited) >= len(enabled):
        core.log(f"居民单：{'、'.join(_KIND_LABEL[k] for k in enabled)}今日次数均已达上限，"
                 f"暂停至次日 00:00")
    else:
        rest = [k for k in enabled if k not in limited]
        core.log(f"居民单：{kind}今日次数已达上限，暂停至次日 00:00，"
                 f"继续处理{'、'.join(_KIND_LABEL[k] for k in rest)}")


def _do_normal(page, items: list, budget: int) -> int:
    """交付普通居民单（orderMap 1-6）；需看广告的位置跳过，单轮最多 budget 个"""
    done = 0
    total = 0
    video = 0
    for o in sorted(items, key=lambda x: x.get("boxId") or 0):
        total += 1
        if o.get("isVideo"):
            video += 1
            _skip_ad(f"normal:{o.get('boxId')}", f"普通居民单（位置 {o.get('boxId')}）")
            continue
        if done >= budget or core.STOP:
            break
        if _LIMIT_UNTIL.get("normal", 0.0) > time.time():
            break
        box = o.get("boxId")
        if time.time() < _SPECIAL_RETRY.get(f"normal:{box}", 0):
            continue
        # 广告未解锁成功时 flowers 仍为空；普通空单也在这里跳过
        if not o or not o.get("flowers"):
            continue
        if not o.get("ready"):
            continue
        if not o.get("enough"):
            lack = "，".join(f"{f['id']} 需{f['need']}有{f['have']}"
                            for f in o["flowers"] if f["have"] < f["need"])
            core.log(f"  普通居民单 跳过：花材不足（{lack}）")
            continue
        r = page.evaluate(RESIDENT_ORDER_JS, box) or {}
        if not r.get("ok"):
            core.log(f"  普通居民单 跳过：{r.get('reason') or '接口不可用'}")
            continue
        res = resident_wait(page)
        core.note_rqst(bool(res.get("done")))
        if res.get("ok"):
            done += 1
            core.log(f"  普通居民单 交付成功（订单 {box}）")
        else:
            why = res.get("err") or "超时"
            core.log(f"  普通居民单 交付失败（订单 {box}）：{why}")
            if "5000" in str(why):
                # 一次被拒就停手：继续交付只会让服务端把锁号时间不断刷新
                core.log_denied_call("resident_normal", {"box": box, "err": why})
                core.note_denied("普通居民单交付 code=5000")
                core.risk_stop("普通居民单交付")
                break
            if "今日完成订单次数已达上限" in why:
                _LIMIT_UNTIL["normal"] = _next_midnight_ts()
                break
            if "广告" in why or "解锁" in why or "视频" in why:
                _skip_ad("normal", "普通居民单")
                continue
            if "频繁" in why:
                _SPECIAL_RETRY[f"normal:{box}"] = time.time() + 300
        page.wait_for_timeout(int(random.uniform(8, 12) * 1000))
    if total and video >= total:
        # 所有普通居民单位置的订单都要看广告：整类暂停，等人工领广告后恢复
        _stop_type("normal", "普通居民单")
    return done


def do_orders(page, args) -> int:
    """交付启用的居民单类型（绸缎单 / 建材单 / 普通居民单）。

    每种类型各自有每日次数上限：一类到上限只暂停这一类，其它类型继续做；
    启用的类型全部到上限才整体暂停到次日 00:00。单轮交付数量由
    resident_order_max 限制，避免一次把花材用光。
    """
    global _next_at, _BONUS_OFF_LOGGED
    # 每轮刷新一次加成剩余时间，供控制台展示与业务暂停判断（只读，不看广告）
    try:
        bonus = write_bonus_snapshot(page)
    except Exception:
        bonus = {}
    bonus_ok = bool(bonus.get("active"))
    if bonus_ok and _BONUS_OFF_LOGGED:
        _BONUS_OFF_LOGGED = False
        core.log("居民单：广告加成已恢复，普通居民单继续处理", mod="居民订单")
    # 今日完成数由主循环每轮刷新；这里拿不到时兜底读一次
    counts = last_counts()
    if not counts:
        try:
            counts = write_counts_snapshot(page, args)
        except Exception:
            counts = {}
    now = time.time()
    enabled = _enabled_types(args)
    if not enabled:
        return 0
    # 绸缎/建材今日完成数达到游戏上限（默认 120）时直接暂停，避免每轮无效请求
    if counts:
        limits = counts.get("limits") or {}
        done_map = counts.get("counts") or {}
        for key in enabled:
            if key not in ("satin", "decorate"):
                continue
            limit = int(limits.get(key) or 0)
            done = int(done_map.get(key) or 0)
            if limit > 0 and done >= limit and not _LIMIT_UNTIL.get(key):
                _LIMIT_UNTIL[key] = _next_midnight_ts()
                _note_limit(key, _KIND_LABEL[key], enabled)
    # 页面「订单上限」：今日居民单合计（普通/绸缎/建材/团体）达到后停止接单
    if total_limit_reached(args, counts):
        note_total_limit(total_limit(args))
        return 0
    if now < _next_at:
        return 0
    # 跨零点后按订单类型分别恢复
    for key in enabled:
        until = _LIMIT_UNTIL.get(key, 0.0)
        if until and now >= until:
            _LIMIT_UNTIL[key] = 0.0
            core.log(f"居民单：已跨零点，恢复处理{_KIND_LABEL[key]}")
    if all(_LIMIT_UNTIL.get(k, 0.0) > now for k in enabled):
        return 0

    st = page.evaluate(RESIDENT_STATE_JS)
    if not st.get("ok"):
        core.log(f"居民单跳过：{st.get('reason')}")
        _next_at = now + _INTERVAL_NORMAL
        return 0

    # 需看广告的订单现在会自动解锁，检查间隔固定 1 分钟即可
    _next_at = now + _INTERVAL_NORMAL

    order_max = max(1, int(getattr(args, "resident_order_max", 3) or 3))
    if args.dry_run:
        for key in enabled:
            kind = _KIND_LABEL[key]
            if _LIMIT_UNTIL.get(key, 0.0) > time.time():
                core.log(f"  [{kind}] 今日已达上限，跳过（其它类型继续）")
                continue
            if key == "normal":
                for o in st.get("normal") or []:
                    core.log(f"  [{kind}] 订单 {o.get('boxId')} npc={o.get('npcId')} "
                             + ("[需看广告，跳过] " if o.get("isVideo") else "")
                             + f"需要 {_brief(o.get('flowers') or [])} → {_state_text(o)}")
            else:
                o = st.get(key) or {}
                core.log(f"  [{kind}] npc={o.get('npcId')} "
                         + ("[需看广告，跳过] " if o.get("isVideo") else "")
                         + f"需要 {_brief(o.get('flowers') or [])} → {_state_text(o)}")
        return 0

    done = 0
    for key in enabled:
        if done >= order_max:
            break
        kind = _KIND_LABEL[key]
        if _LIMIT_UNTIL.get(key, 0.0) > time.time():
            continue          # 这一类今天已到上限，其它类型照常处理
        if key == "normal":
            # 加成无效时普通居民单整类暂停（绸缎/建材照常）
            if not bonus_ok:
                if not _BONUS_OFF_LOGGED:
                    core.log("居民单：广告加成未生效，暂停普通居民单"
                             "（绸缎单/建材单照常）", mod="居民订单")
                    _BONUS_OFF_LOGGED = True
                continue
            items = st.get("normal") or []
            # 人工看完广告后，只要有一个位置不再需要广告，就恢复整类
            if _type_stopped("normal") and any(not o.get("isVideo") for o in items):
                _resume_type("normal")
            if _type_stopped("normal"):
                continue      # 所有位置都还是广告单：整类暂停，其它类型照常
            done += _do_normal(page, items, order_max - done)
            if core.STOP:
                break
            continue
        o = st.get(key) or {}
        if _type_stopped(key):
            if o and not o.get("isVideo"):
                _resume_type(key)     # 人工已看完广告：恢复该类
            else:
                continue          # 该类遇到需看广告的单，暂停中，其它类型照常
        if not o or not o.get("flowers"):
            continue
        if time.time() < _SPECIAL_RETRY.get(key, 0):
            continue
        if o.get("isVideo"):
            # 该类订单需看广告：只停止这一类，其它类型本轮继续
            _stop_type(key, kind)
            continue
        if not o["ready"]:
            continue
        if not o["enough"]:
            lack = "，".join(f"{f['id']} 需{f['need']}有{f['have']}"
                            for f in o["flowers"] if f["have"] < f["need"])
            core.log(f"  {kind} 跳过：花材不足（{lack}）")
            continue
        page.evaluate(RESIDENT_SPECIAL_JS, key)
        res = resident_wait(page)
        core.note_rqst(bool(res.get("done")))
        if res.get("ok"):
            done += 1
            core.log(f"  {kind} 交付成功")
        else:
            why = res.get("err") or "超时"
            core.log(f"  {kind} 交付失败：{why}")
            if "5000" in str(why):
                # 与顾客单一致：一次被拒立即停手，不在锁号边缘继续发交付请求
                core.log_denied_call("resident_special",
                                     {"kind": key, "order": o, "err": why})
                core.note_denied(f"{kind}交付 code=5000")
                core.risk_stop(f"{kind}交付")
                break
            if "今日完成订单次数已达上限" in why:
                _LIMIT_UNTIL[key] = _next_midnight_ts()
                _note_limit(key, kind, enabled)
                continue
            if "广告" in why or "解锁" in why or "视频" in why:
                _skip_ad(key, kind)
                continue
            if "频繁" in why:
                if ad_res is not None:
                    core.log(f"  {kind} 操作频繁，5 秒后重试交付")
                    page.wait_for_timeout(5000)
                    page.evaluate(RESIDENT_SPECIAL_JS, key)
                    res2 = resident_wait(page)
                    core.note_rqst(bool(res2.get("done")))
                    if res2.get("ok"):
                        done += 1
                        core.log(f"  {kind} 交付成功（重试）")
                        continue
                    core.log(f"  {kind} 重试仍失败：{res2.get('err') or '超时'}")
                _SPECIAL_RETRY[key] = time.time() + 300
        page.wait_for_timeout(int(random.uniform(10, 14) * 1000))

    if done:
        core.log(f"居民单完成 {done} 单")
    # 交付/看广告后可能留下订单弹窗或广告卡提示，统一关掉，避免挡住主界面
    closed = page.evaluate(RESIDENT_DLG_CLEAN_JS) or {}
    if closed.get("closed"):
        core.log(f"居民单：已关闭弹窗 {'、'.join(closed['closed'])}")
    return done
